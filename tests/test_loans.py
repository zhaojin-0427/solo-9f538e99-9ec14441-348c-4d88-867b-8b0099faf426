"""借还业务端到端 + 并发/幂等/原子性测试。

覆盖需求：
- 器材员从现有卡号选卡开编号借条，押金为整数分；
- 同一卡只能有一张未归还借条（表单 + API + 库约束）；
- 袋结算去重、当场结清、押金计入本袋、已归还/查无逐项说明；
- 两袋重叠同一张借条只有一袋计入退款（真实线程并发）；
- 保存失败整体回滚，借条与袋账照旧；
- 同袋号同名单重交返回首次明细与总额，新 App 实例（模拟重启）后依旧；
- 同袋号改名单退回且不动账。
"""
import os
import re
import sqlite3
import tempfile
import threading

import pytest

from app import create_app
from app import loan_service as svc


@pytest.fixture()
def db_path():
    tmp = tempfile.mkdtemp()
    return os.path.join(tmp, "loan.db")


@pytest.fixture()
def app(db_path):
    application = create_app(db_path=db_path)
    application.config["TESTING"] = True
    return application


@pytest.fixture()
def client(app):
    return app.test_client()


def create_card(client, card_no):
    rv = client.post("/cards", data={"card_no": card_no}, follow_redirects=True)
    assert rv.status_code == 200
    return rv


def create_receipt_form(client, card_no, borrower="张三", deposit="1500"):
    return client.post("/loans/receipts", data={
        "card_no": card_no, "borrower": borrower, "deposit_fen": deposit,
    }, follow_redirects=True)


def settle_form(client, bag_no, nos):
    return client.post("/loans/bags/settle", data={
        "bag_no": bag_no, "receipt_nos": nos,
    }, follow_redirects=True)


def get_receipts(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM loan_receipt ORDER BY id")]
    finally:
        conn.close()


def seed_card(db_path, card_no):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO card (card_no) VALUES (?)", (card_no,))
        conn.commit()
    finally:
        conn.close()


def get_bag_items(db_path, bag_no):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM bag_item WHERE bag_no=? ORDER BY id", (bag_no,))]
    finally:
        conn.close()


# ---------- 页面与开借条 ----------

def test_loans_page_renders_forms_and_nav(client):
    rv = client.get("/loans")
    assert rv.status_code == 200
    body = rv.data.decode()
    assert "指卡借还台" in body
    assert "开具借条" in body
    assert "按袋结清" in body
    assert "押金（整数分）" in body
    # 全站导航都有借还页入口
    assert "/loans" in client.get("/").data.decode()


def test_clerk_creates_numbered_receipt_from_existing_card(client, db_path):
    create_card(client, "C-1001")
    rv = create_receipt_form(client, "C-1001", borrower="李四", deposit="2000")
    body = rv.data.decode()
    assert "借条 J" in body and "已开具" in body
    assert "2000 分" in body and "20.00 元" in body

    receipts = get_receipts(db_path)
    assert len(receipts) == 1
    r = receipts[0]
    assert r["card_no"] == "C-1001"
    assert r["borrower"] == "李四"
    assert r["deposit_fen"] == 2000
    assert r["status"] == "open"
    assert r["receipt_no"].startswith("J")
    assert len(r["receipt_no"]) == len("J20261202-0001")  # J + 8 位日期 + - + 4 位序号
    assert re.fullmatch(r"J\d{8}-\d{4}", r["receipt_no"])
    # 下拉中该卡变为禁用的“已有未还借条”
    page = client.get("/loans").data.decode()
    assert 'value="C-1001" disabled' in page


def test_receipt_requires_existing_card(client, db_path):
    rv = create_receipt_form(client, "GHOST", deposit="100")
    assert "不在现有卡号名录中".encode() in rv.data
    assert get_receipts(db_path) == []


def test_same_card_cannot_have_two_open_receipts(client, db_path):
    create_card(client, "C-DUP")
    assert create_receipt_form(client, "C-DUP", deposit="100").status_code == 200
    # 第二张未还借条被拒
    rv = create_receipt_form(client, "C-DUP", borrower="王五", deposit="200")
    assert "已有一张未归还借条".encode() in rv.data
    receipts = get_receipts(db_path)
    assert len(receipts) == 1 and receipts[0]["borrower"] == "张三"

    # API 同样拒绝（409）
    rv = client.post("/loans/api/receipts", json={
        "card_no": "C-DUP", "borrower": "赵六", "deposit_fen": 300})
    assert rv.status_code == 409
    assert rv.get_json()["error"] == "receipt_conflict"
    assert len(get_receipts(db_path)) == 1


def test_card_can_reborrow_after_returned(client, db_path):
    create_card(client, "C-RE")
    create_receipt_form(client, "C-RE", deposit="500")
    rn = get_receipts(db_path)[0]["receipt_no"]
    settle_form(client, "B-RET", rn)
    # 归还后可再开
    rv = create_receipt_form(client, "C-RE", borrower="新借用人", deposit="600")
    assert "已开具".encode() in rv.data
    receipts = get_receipts(db_path)
    assert len(receipts) == 2
    assert [r["status"] for r in receipts] == ["returned", "open"]


@pytest.mark.parametrize("bad_deposit", ["abc", "12.5", "1200.0", "-1", ""])
def test_bad_deposit_rejected(client, db_path, bad_deposit):
    create_card(client, "C-BAD")
    rv = client.post("/loans/receipts", data={
        "card_no": "C-BAD", "borrower": "甲", "deposit_fen": bad_deposit,
    }, follow_redirects=True)
    assert "整数分".encode() in rv.data or "不能为空".encode() in rv.data
    assert get_receipts(db_path) == []


def test_empty_borrower_and_bag_no_rejected(client):
    create_card(client, "C-X")
    rv = client.post("/loans/receipts", data={
        "card_no": "C-X", "borrower": "  ", "deposit_fen": "100",
    }, follow_redirects=True)
    assert "借用人不能为空".encode() in rv.data

    rv = client.post("/loans/bags/settle", data={"bag_no": "  ", "receipt_nos": "J1"},
                      follow_redirects=True)
    assert "袋号不能为空".encode() in rv.data
    rv = client.post("/loans/bags/settle", data={"bag_no": "B1", "receipt_nos": " , , "},
                      follow_redirects=True)
    assert "至少填写一个借条号".encode() in rv.data


# ---------- 袋结算主流程 ----------

def _seed_two_receipts(client, db_path):
    create_card(client, "C-A")
    create_card(client, "C-B")
    client.post("/loans/api/receipts", json={"card_no": "C-A", "borrower": "甲", "deposit_fen": 1000})
    client.post("/loans/api/receipts", json={"card_no": "C-B", "borrower": "乙", "deposit_fen": 2500})
    receipts = get_receipts(db_path)
    return receipts[0]["receipt_no"], receipts[1]["receipt_no"]


def test_bag_settle_dedupes_and_counts_deposits(client, db_path):
    rn1, rn2 = _seed_two_receipts(client, db_path)
    # 名单里 rn1 重复两次，且混用逗号/换行/空格
    rv = settle_form(client, "B-OK-1", f"{rn1}\n{rn2}, {rn1}，{rn2}")
    body = rv.data.decode()
    assert "结清完成" in body
    assert "应退押金合计" in body  # 明细页
    assert "3500" in body and "35.00" in body
    assert "当场结清" in body

    detail = client.get("/loans/bags/B-OK-1")
    assert detail.status_code == 200
    dbody = detail.data.decode()
    assert "本袋应退押金合计" in dbody
    assert "3500</b> 分" in dbody and "35.00</b> 元" in dbody
    assert f"借条 {rn1}" in dbody and f"借条 {rn2}" in dbody

    items = get_bag_items(db_path, "B-OK-1")
    assert [i["receipt_no"] for i in items] == [rn1, rn2]  # 去重保序
    assert all(i["outcome"] == "settled" for i in items)
    assert sum(i["deposit_fen"] for i in items) == 3500

    for r in get_receipts(db_path):
        assert r["status"] == "returned"
        assert r["settled_bag_no"] == "B-OK-1"
        assert r["returned_at"]


def test_mixed_bag_explains_returned_and_missing_items(client, db_path):
    rn1, _ = _seed_two_receipts(client, db_path)
    settle_form(client, "B-FIRST", rn1)

    # 第二袋：rn1 已被 B-FIRST 结清 + 一个查无借条号
    rv = settle_form(client, "B-SECOND", f"{rn1}, J-NOT-EXIST-9999")
    body = rv.data.decode()
    assert "结清完成" in body
    assert "逐项说明 2 条" in body
    assert "0 分" in body or ">0<" not in body  # 合计为 0

    items = get_bag_items(db_path, "B-SECOND")
    by_no = {i["receipt_no"]: i for i in items}
    assert by_no[rn1]["outcome"] == "already_returned"
    assert by_no[rn1]["deposit_fen"] == 0
    assert "B-FIRST" in by_no[rn1]["detail"]
    assert by_no["J-NOT-EXIST-9999"]["outcome"] == "not_found"
    assert "查无借条" in by_no["J-NOT-EXIST-9999"]["detail"]

    bag = svc.get_bag_result(db_path, "B-SECOND")
    assert bag.total_fen == 0
    assert bag.settled_count == 0 and bag.explained_count == 2
    # rn1 的押金仍只在第一袋账上
    first = svc.get_bag_result(db_path, "B-FIRST")
    assert first.total_fen == 1000


# ---------- 并发重叠 ----------

def test_two_bags_overlapping_receipt_only_one_refund(app, db_path):
    seed_card(db_path, "C-OVL")
    svc.create_receipt(db_path, "C-OVL", "重叠借用人", 1234)
    rn = svc.list_open_receipts(db_path)[0]["receipt_no"]

    outcomes = {}
    barrier = threading.Barrier(2)

    def worker(bag_no):
        barrier.wait()  # 尽量让两个事务同时发起
        outcomes[bag_no] = svc.settle_bag(db_path, bag_no, [rn])

    t1 = threading.Thread(target=worker, args=("B-OVERLAP-1",))
    t2 = threading.Thread(target=worker, args=("B-OVERLAP-2",))
    t1.start(); t2.start(); t1.join(timeout=30); t2.join(timeout=30)
    assert not t1.is_alive() and not t2.is_alive()

    settled = [r for r in outcomes.values() if r.items[0].outcome == svc.SETTLED]
    explained = [r for r in outcomes.values() if r.items[0].outcome == svc.ALREADY_RETURNED]
    assert len(settled) == 1, outcomes
    assert len(explained) == 1, outcomes
    assert settled[0].total_fen == 1234
    assert explained[0].total_fen == 0
    winner = settled[0].bag_no
    loser = explained[0].bag_no
    assert "B-OVERLAP" in winner and winner != loser

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        r = conn.execute("SELECT * FROM loan_receipt WHERE receipt_no=?", (rn,)).fetchone()
        assert r["status"] == "returned"
        assert r["settled_bag_no"] == winner
        cnt = conn.execute(
            "SELECT COUNT(*) c FROM bag_item WHERE outcome='settled' AND receipt_no=?",
            (rn,)).fetchone()["c"]
        assert cnt == 1  # 全库只有一条计入退款的明细
        bag_total = conn.execute(
            "SELECT COALESCE(SUM(total_fen),0) s FROM bag_settlement").fetchone()["s"]
        assert bag_total == 1234  # 两袋总额之和也只有一张押金
    finally:
        conn.close()


def test_concurrent_same_bag_same_list_converges_to_one_settlement(app, db_path):
    seed_card(db_path, "C-SB")
    svc.create_receipt(db_path, "C-SB", "同袋", 800)
    rn = svc.list_open_receipts(db_path)[0]["receipt_no"]
    results = []
    errors = []
    barrier = threading.Barrier(2)

    def worker():
        barrier.wait()
        try:
            results.append(svc.settle_bag(db_path, "B-SAME", [rn]))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads: t.start()
    for t in threads: t.join(timeout=30)
    assert not errors, errors
    assert len(results) == 2
    assert {r.replayed for r in results} == {False, True}  # 一个首结，一个回放
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        assert conn.execute("SELECT COUNT(*) c FROM bag_settlement WHERE bag_no='B-SAME'").fetchone()["c"] == 1
        assert conn.execute("SELECT COUNT(*) c FROM bag_item WHERE bag_no='B-SAME'").fetchone()["c"] == 1
    finally:
        conn.close()


# ---------- 幂等重交 / 重启 ----------

def test_resubmit_same_bag_same_list_returns_first_result(client, db_path):
    rn1, rn2 = _seed_two_receipts(client, db_path)
    first = client.post("/loans/api/settle", json={
        "bag_no": "B-IDEM", "receipt_nos": [rn1, rn2]})
    assert first.status_code == 200
    first_json = first.get_json()
    assert first_json["replayed"] is False
    assert first_json["total_fen"] == 3500

    # 同袋同名单：顺序打乱 + 重复 + 分隔符变体，仍返回首次明细
    second = client.post("/loans/api/settle", json={
        "bag_no": "B-IDEM", "receipt_nos": [rn2, rn1, rn1]})
    assert second.status_code == 200
    second_json = second.get_json()
    assert second_json["replayed"] is True
    assert second_json["total_fen"] == first_json["total_fen"] == 3500
    assert [i["receipt_no"] for i in second_json["items"]] == [rn1, rn2]  # 首次顺序
    assert [i["detail"] for i in second_json["items"]] == [i["detail"] for i in first_json["items"]]

    # HTML 表单重交 -> 明细页带“重交命中”横幅
    rv = settle_form(client, "B-IDEM", f"{rn2} {rn1}")
    assert "重交命中（幂等返回）".encode() in rv.data
    assert "3500 分".encode() in rv.data

    # 没有产生第二条袋主记录 / 第二条明细
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        assert conn.execute("SELECT COUNT(*) c FROM bag_settlement WHERE bag_no='B-IDEM'").fetchone()["c"] == 1
        assert conn.execute("SELECT COUNT(*) c FROM bag_item WHERE bag_no='B-IDEM'").fetchone()["c"] == 2
        # 借条仍只归属于 B-IDEM
        for r in conn.execute("SELECT settled_bag_no FROM loan_receipt"):
            assert r[0] == "B-IDEM"
    finally:
        conn.close()


def test_replay_survives_service_restart(db_path):
    """新建 App（等价于服务重启）指向同一 DB 文件，重交仍返回首次结果。"""
    app1 = create_app(db_path=db_path)
    app1.config["TESTING"] = True
    c1 = app1.test_client()
    create_card(c1, "C-RST")
    r = c1.post("/loans/api/receipts", json={
        "card_no": "C-RST", "borrower": "重启测试", "deposit_fen": 999})
    rn = r.get_json()["receipt"]["receipt_no"]
    first = c1.post("/loans/api/settle", json={"bag_no": "B-RST", "receipt_nos": [rn]}).get_json()
    assert first["total_fen"] == 999

    # 模拟进程重启：全新应用工厂、全新连接池
    app2 = create_app(db_path=db_path)
    app2.config["TESTING"] = True
    c2 = app2.test_client()
    rv = c2.post("/loans/api/settle", json={"bag_no": "B-RST", "receipt_nos": [rn]})
    assert rv.status_code == 200
    again = rv.get_json()
    assert again["replayed"] is True
    assert again["total_fen"] == 999
    assert again["items"][0]["outcome"] == "settled"
    assert again["items"][0]["detail"] == first["items"][0]["detail"]
    page = c2.get("/loans/bags/B-RST")
    assert page.status_code == 200 and "999 分".encode() in page.data


def test_same_bag_changed_list_is_rejected(client, db_path):
    rn1, rn2 = _seed_two_receipts(client, db_path)
    settle_form(client, "B-CHG", rn1)  # 首次名单只有 rn1

    # API 改名单 -> 409，并带回首次结果
    rv = client.post("/loans/api/settle", json={
        "bag_no": "B-CHG", "receipt_nos": [rn1, rn2]})
    assert rv.status_code == 409
    payload = rv.get_json()
    assert payload["error"] == "bag_list_mismatch"
    assert payload["first_list"] == [rn1]
    assert payload["first_total_fen"] == 1000

    # HTML 改名单 -> 退回提示，且 B-CHG 仍是首次的 1 条明细、rn2 仍未归还
    rv = settle_form(client, "B-CHG", f"{rn2}, {rn1}")
    assert "同袋号改名单一律退回".encode() in rv.data
    items = get_bag_items(db_path, "B-CHG")
    assert [i["receipt_no"] for i in items] == [rn1]
    receipts = {r["receipt_no"]: r for r in get_receipts(db_path)}
    assert receipts[rn2]["status"] == "open"
    assert receipts[rn1]["settled_bag_no"] == "B-CHG"

    # 首次明细与总额未被改写
    bag = svc.get_bag_result(db_path, "B-CHG")
    assert bag.total_fen == 1000 and len(bag.items) == 1


# ---------- 保存失败原子性 ----------

def test_save_failure_rolls_back_receipts_and_bag(app, db_path):
    seed_card(db_path, "C-FAIL")
    svc.create_receipt(db_path, "C-FAIL", "故障注入", 777)
    rn = svc.list_open_receipts(db_path)[0]["receipt_no"]

    # 在 bag_item 上注入失败触发器：明细写入时 ABORT
    admin = sqlite3.connect(db_path)
    admin.execute(
        """CREATE TRIGGER fail_bag_item_insert
           BEFORE INSERT ON bag_item
           BEGIN
             SELECT RAISE(ABORT, 'injected save failure');
           END"""
    )
    admin.commit()
    admin.close()

    with pytest.raises(sqlite3.Error):
        svc.settle_bag(db_path, "B-FAIL", [rn])

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        r = conn.execute("SELECT * FROM loan_receipt WHERE receipt_no=?", (rn,)).fetchone()
        assert r["status"] == "open" and r["settled_bag_no"] is None
        assert conn.execute("SELECT COUNT(*) c FROM bag_settlement").fetchone()["c"] == 0
        assert conn.execute("SELECT COUNT(*) c FROM bag_item").fetchone()["c"] == 0
    finally:
        conn.close()

    # 故障解除（删触发器）后同一袋可以正常结算
    admin = sqlite3.connect(db_path)
    admin.execute("DROP TRIGGER fail_bag_item_insert")
    admin.commit()
    admin.close()
    result = svc.settle_bag(db_path, "B-FAIL", [rn])
    assert result.total_fen == 777 and result.items[0].outcome == svc.SETTLED


# ---------- 解析工具 ----------

def test_normalize_receipt_list_dedupes_and_splits():
    assert svc.normalize_receipt_list("A1\nA1, B2，C3、D4;E5") == ["A1", "B2", "C3", "D4", "E5"]
    assert svc.normalize_receipt_list(["X", "X", " Y ", "Z,Y"]) == ["X", "Y", "Z"]
    assert svc.normalize_receipt_list("  ,  ") == []
    with pytest.raises(svc.LoanError):
        svc.parse_fen("12.0", "押金")
    assert svc.parse_fen(1500, "押金") == 1500
    with pytest.raises(svc.LoanError):
        svc.parse_fen("-3", "押金")
