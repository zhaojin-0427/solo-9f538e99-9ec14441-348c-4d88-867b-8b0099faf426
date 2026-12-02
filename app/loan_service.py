"""借条 / 袋结算领域服务（纯 SQLite，无 Web 依赖）。

业务规则（对应需求）：

1. 器材员从 ``card`` 表现有卡号中选卡，填借用人与押金（整数分），开具带编号的借条。
2. 同一卡号至多有一张 ``open``（未归还）借条：应用检查 + 部分唯一索引双保险。
3. 回收员在借还页填袋号与本袋指卡的借条号名单，一次结清一袋：
   - 名单先去重（空白/逗号/分号分隔均可，保序去重）；
   - 未归还借条在事务内用条件 UPDATE 当场认领并结清，押金计入本袋应退总额；
   - 已归还 / 查无借条的逐项给出说明，押金不计入本袋；
4. 两袋同时交来同一张借条：结算事务以 ``BEGIN IMMEDIATE`` 串行化，
   认领用 ``WHERE status='open'`` 条件更新并校验 rowcount，只有一袋能计入退款。
5. 整袋结算（袋主记录 + 逐项明细 + 借条状态变更）在一个事务内提交，
   任何异常都回滚——保存失败时借条与袋账都照旧。
6. 同袋号 + 同名单（去重后集合一致）重交：不做任何写入，返回首次固化的
   明细与总额；数据落 SQLite，服务重启后依然如此。
7. 同袋号 + 不同名单：抛 ``BagListMismatch`` 退回，不产生新记录。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable

# 逐项结果类型
SETTLED = "settled"                  # 未归还 -> 本袋当场结清，押金计入退款
ALREADY_RETURNED = "already_returned"  # 借条已归还（可能由别的袋结清）
NOT_FOUND = "not_found"              # 查无借条

OUTCOME_CN = {
    SETTLED: "当场结清",
    ALREADY_RETURNED: "已归还",
    NOT_FOUND: "查无借条",
}


class LoanError(ValueError):
    """输入或业务规则不满足（路由层转成退回提示 / 400）。"""


class ReceiptConflict(LoanError):
    """卡号已有未归还借条，或借条号冲突。"""


class BagListMismatch(LoanError):
    """同袋号但名单与首次结算不一致——按需求退回。"""

    def __init__(self, bag_no: str, first_list: list[str], first_total_fen: int,
                 submitted_list: list[str], first_result: "BagSettlementResult | None" = None):
        self.bag_no = bag_no
        self.first_list = first_list
        self.first_total_fen = first_total_fen
        self.submitted_list = submitted_list
        self.first_result = first_result
        super().__init__(
            f"袋号 {bag_no} 已按另一名单完成首次结算"
            f"（{len(first_list)} 个借条，应退 {first_total_fen} 分）；同袋号不得更改名单。"
        )


# ---------- 连接与工具 ----------

def connect(db_path: str) -> sqlite3.Connection:
    """开一个 autocommit 风格连接，事务由本模块显式 BEGIN/COMMIT 控制。"""
    conn = sqlite3.connect(db_path, isolation_level=None, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def parse_fen(value: Any, field_name: str = "押金") -> int:
    """把表单/JSON 里的押金解析为整数分；拒绝小数、负数与非数字。"""
    if isinstance(value, bool):  # bool 是 int 子类，显式拒绝
        raise LoanError(f"{field_name}必须是整数分")
    if isinstance(value, int):
        n = value
        if n < 0:
            raise LoanError(f"{field_name}不能为负")
        if n > 100_000_000:
            raise LoanError(f"{field_name}超出合理范围")
        return n
    text = str(value if value is not None else "").strip()
    if not text:
        raise LoanError(f"{field_name}不能为空（单位：整数分，1 元 = 100 分）")
    if "." in text or "e" in text.lower():
        raise LoanError(f"{field_name}必须是整数分，不能含小数（例如 1500 表示 15.00 元）")
    try:
        n = int(text)
    except (TypeError, ValueError):
        raise LoanError(f"{field_name}必须是整数分（例如 1500 表示 15.00 元）")
    if n < 0:
        raise LoanError(f"{field_name}不能为负")
    if n > 100_000_000:  # 100 万元上限，纯防误填
        raise LoanError(f"{field_name}超出合理范围")
    return n


def normalize_receipt_list(raw: Any) -> list[str]:
    """把文本/列表解析为去重保序的借条号名单。

    文本支持换行、空白、中英文逗号、顿号、分号分隔；列表逐项再按分隔符切分。
    """
    separators = ("，", "、", ";", "；", ",")

    def split_tokens(text: str) -> list[str]:
        for ch in separators + ("\n", "\r", "\t"):
            text = text.replace(ch, " ")
        return text.split()

    if raw is None:
        return []
    if isinstance(raw, str):
        tokens = split_tokens(raw)
    elif isinstance(raw, Iterable):
        tokens: list[str] = []
        for item in raw:
            if item is None:
                continue
            tokens.extend(split_tokens(str(item)))
    else:
        raise LoanError("借条号名单格式不正确")

    seen: set[str] = set()
    result: list[str] = []
    for token in tokens:
        token = token.strip()
        if not token or token in seen:
            continue
        seen.add(token)
        result.append(token)
    return result


def fen_display(fen: int) -> str:
    """整数分 -> 元字符串，不用浮点。"""
    return f"{fen // 100}.{fen % 100:02d}"


def generate_receipt_no(conn: sqlite3.Connection) -> str:
    """生成日期+当日序号的借条编号，如 J20261202-0007。

    调用方必须持有 BEGIN IMMEDIATE 写事务，序号计数与插入之间不会有
    其他创建者插入；receipt_no UNIQUE 再兜底。
    """
    day = datetime.now().strftime("%Y%m%d")
    prefix = f"J{day}-"
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM loan_receipt WHERE receipt_no LIKE ?",
        (prefix + "%",),
    ).fetchone()
    return f"{prefix}{row['c'] + 1:04d}"


# ---------- 结果结构 ----------

@dataclass
class BagItemResult:
    receipt_no: str
    outcome: str
    deposit_fen: int
    detail: str
    receipt_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_no": self.receipt_no,
            "outcome": self.outcome,
            "outcome_cn": OUTCOME_CN[self.outcome],
            "deposit_fen": self.deposit_fen,
            "deposit_yuan": fen_display(self.deposit_fen),
            "detail": self.detail,
            "receipt_id": self.receipt_id,
        }


@dataclass
class BagSettlementResult:
    bag_no: str
    receipt_list: list[str]
    total_fen: int
    items: list[BagItemResult] = field(default_factory=list)
    replayed: bool = False
    settled_at: str | None = None

    @property
    def total_yuan(self) -> str:
        return fen_display(self.total_fen)

    @property
    def settled_count(self) -> int:
        return sum(1 for i in self.items if i.outcome == SETTLED)

    @property
    def explained_count(self) -> int:
        return sum(1 for i in self.items if i.outcome != SETTLED)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "bag_no": self.bag_no,
            "replayed": self.replayed,
            "receipt_list": self.receipt_list,
            "total_fen": self.total_fen,
            "total_yuan": self.total_yuan,
            "settled_count": self.settled_count,
            "explained_count": self.explained_count,
            "settled_at": self.settled_at,
            "items": [i.to_dict() for i in self.items],
        }


# ---------- 器材员：开具借条 ----------

def create_receipt(db_path: str, card_no: Any, borrower: Any,
                   deposit_fen: Any) -> dict[str, Any]:
    """为现有卡号开具一张未归还借条。成功返回借条行 dict。"""
    card_no = str(card_no if card_no is not None else "").strip()
    borrower = str(borrower if borrower is not None else "").strip()
    if not card_no:
        raise LoanError("请从现有卡号中选择一张卡")
    if len(card_no) > 64:
        raise LoanError("卡号过长")
    if not borrower:
        raise LoanError("借用人不能为空")
    if len(borrower) > 100:
        raise LoanError("借用人名称过长（最多 100 字）")
    deposit = parse_fen(deposit_fen, "押金")

    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        card = conn.execute(
            "SELECT card_no FROM card WHERE card_no = ?", (card_no,)
        ).fetchone()
        if card is None:
            raise LoanError(
                f"卡号 {card_no} 不在现有卡号名录中：请先在补判台首页“新建指卡”建卡，再开借条。"
            )

        open_row = conn.execute(
            "SELECT receipt_no FROM loan_receipt WHERE card_no = ? AND status = 'open'",
            (card_no,),
        ).fetchone()
        if open_row is not None:
            raise ReceiptConflict(
                f"卡号 {card_no} 已有一张未归还借条 {open_row['receipt_no']}，"
                "同一卡只能有一张未归还的借条；请先在借还页结清对应袋。"
            )

        receipt_no = generate_receipt_no(conn)
        try:
            conn.execute(
                "INSERT INTO loan_receipt "
                "(receipt_no, card_no, borrower, deposit_fen, status) "
                "VALUES (?, ?, ?, ?, 'open')",
                (receipt_no, card_no, borrower, deposit),
            )
        except sqlite3.IntegrityError as exc:
            # 部分唯一索引 / 编号唯一在并发下兜底
            raise ReceiptConflict(f"开具借条失败（可能卡号已有未还借条或编号冲突）：{exc}") from exc
        conn.commit()

        row = conn.execute(
            "SELECT * FROM loan_receipt WHERE receipt_no = ?", (receipt_no,)
        ).fetchone()
        return dict(row)
    except Exception:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


# ---------- 回收员：按袋结清 ----------

def _load_bag_result(conn: sqlite3.Connection, bag_no: str,
                     replayed: bool) -> BagSettlementResult | None:
    bag = conn.execute(
        "SELECT * FROM bag_settlement WHERE bag_no = ?", (bag_no,)
    ).fetchone()
    if bag is None:
        return None
    item_rows = conn.execute(
        "SELECT * FROM bag_item WHERE bag_no = ? ORDER BY id", (bag_no,)
    ).fetchall()
    items = [
        BagItemResult(
            receipt_no=r["receipt_no"],
            outcome=r["outcome"],
            deposit_fen=r["deposit_fen"],
            detail=r["detail"],
            receipt_id=r["receipt_id"],
        )
        for r in item_rows
    ]
    return BagSettlementResult(
        bag_no=bag["bag_no"],
        receipt_list=json.loads(bag["list_json"]),
        total_fen=bag["total_fen"],
        items=items,
        replayed=replayed,
        settled_at=bag["settled_at"],
    )


def settle_bag(db_path: str, bag_no: Any, receipt_nos_raw: Any) -> BagSettlementResult:
    """结清一个袋。详见模块文档字符串的事务/幂等/重叠规则。"""
    bag_no = str(bag_no if bag_no is not None else "").strip()
    if not bag_no:
        raise LoanError("袋号不能为空")
    if len(bag_no) > 64:
        raise LoanError("袋号过长（最多 64 字符）")
    nos = normalize_receipt_list(receipt_nos_raw)
    if not nos:
        raise LoanError("请至少填写一个借条号（重复号会先去重）")

    conn = connect(db_path)
    try:
        # 立即取写锁：两个并发袋结算在此串行，保证“同一张借条只被一个袋认领”。
        conn.execute("BEGIN IMMEDIATE")

        existing = conn.execute(
            "SELECT * FROM bag_settlement WHERE bag_no = ?", (bag_no,)
        ).fetchone()
        if existing is not None:
            first_list: list[str] = json.loads(existing["list_json"])
            if sorted(first_list) == sorted(nos):
                # 同袋号同名单：幂等回放首次明细与总额，不做任何写入。
                result = _load_bag_result(conn, bag_no, replayed=True)
                conn.commit()  # 释放读事务/锁
                assert result is not None
                return result
            # 同袋号改名单：退回，不动任何账。
            first_result = _load_bag_result(conn, bag_no, replayed=False)
            conn.rollback()
            raise BagListMismatch(
                bag_no, first_list, existing["total_fen"], nos, first_result
            )

        items: list[BagItemResult] = []
        total_fen = 0

        for rn in nos:
            receipt = conn.execute(
                "SELECT * FROM loan_receipt WHERE receipt_no = ?", (rn,)
            ).fetchone()

            if receipt is None:
                items.append(BagItemResult(
                    receipt_no=rn,
                    outcome=NOT_FOUND,
                    deposit_fen=0,
                    detail=f"查无借条号“{rn}”：借条台账中没有该编号，本袋不计退款，请核对借条号。",
                ))
                continue

            if receipt["status"] == "returned":
                settled_by = receipt["settled_bag_no"] or "（记录缺失）"
                items.append(BagItemResult(
                    receipt_no=rn,
                    outcome=ALREADY_RETURNED,
                    deposit_fen=0,
                    receipt_id=receipt["id"],
                    detail=(
                        f"借条 {rn}（卡号 {receipt['card_no']}，借用人 {receipt['borrower']}）"
                        f"已归还，由袋 {settled_by} 当场结清；押金 {receipt['deposit_fen']} 分"
                        f"（{fen_display(receipt['deposit_fen'])} 元）已计入该袋应退，"
                        "本袋不重复计退。"
                    ),
                ))
                continue

            # 未归还：条件更新认领。rowcount==1 才说明本袋抢到结清权。
            cur = conn.execute(
                "UPDATE loan_receipt SET status = 'returned', "
                "returned_at = datetime('now'), settled_bag_no = ? "
                "WHERE id = ? AND status = 'open'",
                (bag_no, receipt["id"]),
            )
            if cur.rowcount != 1:
                # 理论上 IMMEDIATE 串行化后不会发生；防御性按“已归还”说明。
                fresh = conn.execute(
                    "SELECT * FROM loan_receipt WHERE id = ?", (receipt["id"],)
                ).fetchone()
                settled_by = (fresh["settled_bag_no"] if fresh else None) or "另一袋"
                items.append(BagItemResult(
                    receipt_no=rn,
                    outcome=ALREADY_RETURNED,
                    deposit_fen=0,
                    receipt_id=receipt["id"],
                    detail=(
                        f"借条 {rn} 在结算瞬间已被袋 {settled_by} 结清，"
                        "本袋不重复计退。"
                    ),
                ))
                continue

            total_fen += receipt["deposit_fen"]
            items.append(BagItemResult(
                receipt_no=rn,
                outcome=SETTLED,
                deposit_fen=receipt["deposit_fen"],
                receipt_id=receipt["id"],
                detail=(
                    f"借条 {rn}（卡号 {receipt['card_no']}，借用人 {receipt['borrower']}，"
                    f"押金 {receipt['deposit_fen']} 分 / {fen_display(receipt['deposit_fen'])} 元）"
                    "原为未归还，本袋当场结清，押金计入本袋应退金额。"
                ),
            ))

        # 袋账与明细同事务落库；任一插入失败整体回滚。
        conn.execute(
            "INSERT INTO bag_settlement (bag_no, list_json, total_fen, item_count) "
            "VALUES (?, ?, ?, ?)",
            (bag_no, json.dumps(nos, ensure_ascii=False), total_fen, len(nos)),
        )
        conn.executemany(
            "INSERT INTO bag_item "
            "(bag_no, receipt_no, outcome, deposit_fen, detail, receipt_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (bag_no, it.receipt_no, it.outcome, it.deposit_fen,
                 it.detail, it.receipt_id)
                for it in items
            ],
        )
        conn.commit()

        result = BagSettlementResult(
            bag_no=bag_no,
            receipt_list=list(nos),
            total_fen=total_fen,
            items=items,
            replayed=False,
            settled_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        return result
    except BagListMismatch:
        # 已在分支内 rollback；直接上抛
        raise
    except Exception:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


# ---------- 查询（页面 / 回放） ----------

def list_cards_for_select(db_path: str) -> list[dict[str, Any]]:
    """现有卡号及其未还借条号（供器材员下拉选卡）。"""
    conn = connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT c.card_no,
                   (SELECT r.receipt_no FROM loan_receipt r
                     WHERE r.card_no = c.card_no AND r.status = 'open'
                     ORDER BY r.id LIMIT 1) AS open_receipt_no
              FROM card c
             ORDER BY c.created_at, c.card_no
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def list_open_receipts(db_path: str) -> list[dict[str, Any]]:
    conn = connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT * FROM loan_receipt
             WHERE status = 'open'
             ORDER BY id DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def list_recent_bags(db_path: str, limit: int = 20) -> list[dict[str, Any]]:
    conn = connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT b.bag_no, b.total_fen, b.item_count, b.settled_at, b.created_at,
                   (SELECT COUNT(*) FROM bag_item i
                     WHERE i.bag_no = b.bag_no AND i.outcome = 'settled') AS settled_count,
                   (SELECT COUNT(*) FROM bag_item i
                     WHERE i.bag_no = b.bag_no AND i.outcome <> 'settled') AS explained_count
              FROM bag_settlement b
             ORDER BY b.rowid DESC
             LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_bag_result(db_path: str, bag_no: str) -> BagSettlementResult | None:
    conn = connect(db_path)
    try:
        return _load_bag_result(conn, bag_no, replayed=False)
    finally:
        conn.close()


def get_receipt(db_path: str, receipt_no: str) -> dict[str, Any] | None:
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM loan_receipt WHERE receipt_no = ?", (receipt_no,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()
