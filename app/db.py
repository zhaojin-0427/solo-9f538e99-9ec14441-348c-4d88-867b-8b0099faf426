"""SQLite 连接管理与建表。

裁决规则（与 matching.py 对应）：
- 一条路线由有序的控制站站号构成，允许同一站号重复出现（重过同站）。
- 指卡/备份读数各带编号、站号、发令后秒数；多余的读数可跳过不用。
- 按路线认定的每一次过站必须引用不同的读数，且时间严格递增。
- 每卡只能确认一次（verdict 中每卡至多一条 confirmed 记录）。
"""
import os
import sqlite3

from flask import Flask, current_app, g


SCHEMA = """
CREATE TABLE IF NOT EXISTS course_control (
    position INTEGER PRIMARY KEY,   -- 站次，从 1 开始
    station  TEXT NOT NULL          -- 站号（字符串，兼容数字/字母代码）
);

CREATE TABLE IF NOT EXISTS card (
    card_no      TEXT PRIMARY KEY,
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS reading (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    card_no     TEXT NOT NULL,
    source      TEXT NOT NULL CHECK (source IN ('card', 'backup')),
    seq_no      INTEGER NOT NULL,           -- 编号（该来源下的录入序号）
    station     TEXT NOT NULL,
    seconds     INTEGER NOT NULL,           -- 发令后的秒数
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (card_no) REFERENCES card(card_no)
);

-- 同一卡、同一来源内编号唯一
CREATE UNIQUE INDEX IF NOT EXISTS uq_reading_source_seq
    ON reading(card_no, source, seq_no);

CREATE TABLE IF NOT EXISTS verdict (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    card_no          TEXT NOT NULL UNIQUE,  -- 每卡只能确认一次
    selected_backup_id INTEGER,             -- 使用的备份读数，纯指卡为 NULL
    filled_position  INTEGER,               -- 备份补在哪个站次
    assignment_json  TEXT NOT NULL,         -- 各站次 -> 读数的完整认定
    confirmed_at     TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (card_no) REFERENCES card(card_no)
);

CREATE TABLE IF NOT EXISTS adjudication_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    card_no     TEXT NOT NULL,
    action      TEXT NOT NULL,              -- confirm / reject
    reason      TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ========== 借还业务：器材员开借条、回收员按袋结清 ==========

-- 借条：器材员基于“现有卡号”(card 表) 开具，带系统编号与整数分押金。
CREATE TABLE IF NOT EXISTS loan_receipt (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_no     TEXT NOT NULL UNIQUE,           -- 借条编号（有编号的借条）
    card_no        TEXT NOT NULL,                   -- 现有卡号，外键到 card
    borrower       TEXT NOT NULL,                   -- 借用人
    deposit_fen    INTEGER NOT NULL CHECK (deposit_fen >= 0),  -- 押金，单位：整数分
    status         TEXT NOT NULL DEFAULT 'open'
                   CHECK (status IN ('open', 'returned')),  -- open=未归还
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    returned_at    TEXT,                            -- 当场结清时间
    settled_bag_no TEXT,                            -- 由哪个袋结清（重叠交袋时唯一归属）
    FOREIGN KEY (card_no) REFERENCES card(card_no)
);

-- 同一卡只能有一张未归还借条：部分唯一索引在库层兜底并发。
CREATE UNIQUE INDEX IF NOT EXISTS uq_loan_open_card
    ON loan_receipt(card_no) WHERE status = 'open';

CREATE INDEX IF NOT EXISTS idx_loan_receipt_card
    ON loan_receipt(card_no);

-- 袋结算主记录：袋号为主键。同袋号首次结算后即固化，重交只回放不重算。
CREATE TABLE IF NOT EXISTS bag_settlement (
    bag_no      TEXT PRIMARY KEY,                  -- 袋号
    list_json   TEXT NOT NULL,                     -- 首次提交、去重保序后的借条号名单
    total_fen   INTEGER NOT NULL DEFAULT 0,        -- 首次结算本袋应退押金总额（分）
    item_count  INTEGER NOT NULL DEFAULT 0,        -- 名单借条条数（去重后）
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    settled_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 袋内逐项结果：首次结算的明细原文，重交/重启后原样返回。
CREATE TABLE IF NOT EXISTS bag_item (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    bag_no       TEXT NOT NULL,
    receipt_no   TEXT NOT NULL,                    -- 提交名单中的借条号（去重后）
    outcome      TEXT NOT NULL
                 CHECK (outcome IN ('settled', 'already_returned', 'not_found')),
    deposit_fen  INTEGER NOT NULL DEFAULT 0,        -- 实际计入本袋退款的押金（分）；未计入为 0
    detail       TEXT NOT NULL,                    -- 逐项说明
    receipt_id   INTEGER,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (bag_no) REFERENCES bag_settlement(bag_no)
);

CREATE INDEX IF NOT EXISTS idx_bag_item_bag ON bag_item(bag_no);
CREATE INDEX IF NOT EXISTS idx_bag_item_receipt ON bag_item(receipt_no);
"""


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        path = current_app.config["DATABASE"]
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        g.db = conn
    return g.db


def close_db(exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db(app: Flask) -> None:
    app.teardown_appcontext(close_db)
    with app.app_context():
        db = get_db()
        db.executescript(SCHEMA)
        db.commit()
