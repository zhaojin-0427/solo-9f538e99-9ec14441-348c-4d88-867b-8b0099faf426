"""借还页路由：器材员开借条 + 回收员按袋结清。

页面路由遵循项目既有 PRG（Post/Redirect/Get）与 flash 约定；
``/loans/api/*`` 另外提供 JSON 接口，便于并发交袋与自动化核对。
"""
import sqlite3

from flask import (
    Blueprint, current_app, flash, jsonify, redirect, render_template,
    request, session, url_for,
)

from . import loan_service as svc

bp = Blueprint("loans", __name__)


def _db_path() -> str:
    return current_app.config["DATABASE"]


def _role() -> str:
    # 借还模块不做角色门禁（与 /course、/cards 一致），仅透传基础模板的身份显示。
    return session.get("role", "reader")


# ---------- 页面 ----------

@bp.route("/loans")
def index():
    path = _db_path()
    return render_template(
        "loans.html",
        cards=svc.list_cards_for_select(path),
        open_receipts=svc.list_open_receipts(path),
        bags=svc.list_recent_bags(path),
        role=_role(),
    )


@bp.route("/loans/receipts", methods=["POST"])
def create_receipt():
    """器材员：从现有卡号选卡，填借用人与整数分押金，开具编号借条。"""
    card_no = request.form.get("card_no", "")
    borrower = request.form.get("borrower", "")
    # 主字段 deposit_fen；兼容只写 deposit 的提交（语义同为整数分）。
    deposit_raw = request.form.get("deposit_fen", "")
    if not str(deposit_raw).strip():
        deposit_raw = request.form.get("deposit", "")
    try:
        receipt = svc.create_receipt(_db_path(), card_no, borrower, deposit_raw)
    except svc.ReceiptConflict as e:
        flash(f"开具失败：{e}", "error")
        return redirect(url_for("loans.index"))
    except svc.LoanError as e:
        flash(f"开具失败：{e}", "error")
        return redirect(url_for("loans.index"))
    except sqlite3.Error as e:
        flash(f"借条保存失败，未产生借条：{e}", "error")
        return redirect(url_for("loans.index"))
    flash(
        f"借条 {receipt['receipt_no']} 已开具：卡号 {receipt['card_no']}，"
        f"借用人 {receipt['borrower']}，押金 {receipt['deposit_fen']} 分"
        f"（{svc.fen_display(receipt['deposit_fen'])} 元）。"
        f"该卡在归还前不能再开新借条。",
        "ok",
    )
    return redirect(url_for("loans.index"))


@bp.route("/loans/bags/settle", methods=["POST"])
def settle_bag():
    """回收员：填袋号 + 借条号名单，一次结清一袋（HTML 表单入口）。"""
    bag_no = request.form.get("bag_no", "")
    raw_list = request.form.get("receipt_nos", "")
    try:
        result = svc.settle_bag(_db_path(), bag_no, raw_list)
    except svc.BagListMismatch as e:
        flash(
            f"退回：{e.bag_no} 已按首次名单结算（{len(e.first_list)} 个借条："
            f"{'、'.join(e.first_list)}；首次应退 {e.first_total_fen} 分 / "
            f"{svc.fen_display(e.first_total_fen)} 元）。同袋号改名单一律退回，"
            "请核对袋号或另用新袋号。",
            "error",
        )
        return redirect(url_for("loans.index"))
    except svc.LoanError as e:
        flash(f"袋结算退回：{e}", "error")
        return redirect(url_for("loans.index"))
    except sqlite3.Error as e:
        # 服务层事务已回滚：借条状态与袋账均保持提交前原样。
        flash(f"袋结算保存失败，本次借条与袋账均未改动（已回滚）：{e}", "error")
        return redirect(url_for("loans.index"))

    if result.replayed:
        flash(
            f"袋 {result.bag_no} 同袋号同名单重交：返回首次结算明细与总额"
            f"（应退 {result.total_fen} 分 / {result.total_yuan} 元），未重复记账。",
            "info",
        )
    else:
        flash(
            f"袋 {result.bag_no} 结清完成：去重后 {len(result.receipt_list)} 个借条，"
            f"当场结清 {result.settled_count} 张，逐项说明 {result.explained_count} 条；"
            f"本袋应退押金合计 {result.total_fen} 分（{result.total_yuan} 元）。",
            "ok",
        )
    return redirect(url_for("loans.bag_detail", bag_no=result.bag_no,
                            replay=1 if result.replayed else None))


@bp.route("/loans/bags/<bag_no>")
def bag_detail(bag_no: str):
    result = svc.get_bag_result(_db_path(), bag_no)
    if result is None:
        flash(f"查无袋号 {bag_no} 的结算记录。", "error")
        return redirect(url_for("loans.index"))
    return render_template(
        "bag.html",
        bag=result,
        replay_flag=request.args.get("replay") == "1",
        role=_role(),
    )


# ---------- JSON API（并发交袋 / 自动化核对） ----------

@bp.route("/loans/api/receipts", methods=["POST"])
def api_create_receipt():
    data = request.get_json(silent=True) or {}
    try:
        receipt = svc.create_receipt(
            _db_path(),
            data.get("card_no", ""),
            data.get("borrower", ""),
            data.get("deposit_fen", data.get("deposit", "")),
        )
    except svc.ReceiptConflict as e:
        return jsonify({"ok": False, "error": "receipt_conflict", "message": str(e)}), 409
    except svc.LoanError as e:
        return jsonify({"ok": False, "error": "validation_error", "message": str(e)}), 400
    except sqlite3.Error as e:
        return jsonify({"ok": False, "error": "save_failed", "message": str(e)}), 500
    return jsonify({"ok": True, "receipt": receipt}), 201


@bp.route("/loans/api/settle", methods=["POST"])
def api_settle_bag():
    data = request.get_json(silent=True) or {}
    bag_no = data.get("bag_no", "")
    raw_list = data.get("receipt_nos", "")
    try:
        result = svc.settle_bag(_db_path(), bag_no, raw_list)
    except svc.BagListMismatch as e:
        return jsonify({
            "ok": False,
            "error": "bag_list_mismatch",
            "message": str(e),
            "bag_no": e.bag_no,
            "first_list": e.first_list,
            "first_total_fen": e.first_total_fen,
            "first_result": e.first_result.to_dict() if e.first_result else None,
        }), 409
    except svc.LoanError as e:
        return jsonify({"ok": False, "error": "validation_error", "message": str(e)}), 400
    except sqlite3.Error as e:
        return jsonify({"ok": False, "error": "save_failed", "message": str(e)}), 500
    return jsonify(result.to_dict()), 200
