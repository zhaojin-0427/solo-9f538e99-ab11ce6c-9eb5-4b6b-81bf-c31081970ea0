"""SQLite 连接与表结构。

数据库路径由环境变量 ``DARKROOM_DB`` 指定，默认位于项目 ``data/`` 目录；
Docker Compose 中指向持久化卷 ``/data/darkroom.db``。
"""

from __future__ import annotations

import os
import sqlite3
from typing import Optional

from flask import Flask, current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    paper_size    TEXT NOT NULL DEFAULT '8×10',   -- 相纸尺寸（与药液槽同尺寸匹配）
    strip_count   INTEGER NOT NULL CHECK (strip_count BETWEEN 1 AND 6),
    status        TEXT NOT NULL DEFAULT 'active'
                  CHECK (status IN ('active', 'completed', 'spoiled')),
    spoil_detail  TEXT,
    finished_at   TEXT
);

CREATE TABLE IF NOT EXISTS targets (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id          INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    strip_index     INTEGER NOT NULL,              -- 1-based 条带编号
    target_seconds  INTEGER NOT NULL CHECK (target_seconds BETWEEN 0 AND 6),
    UNIQUE (job_id, strip_index)
);

CREATE TABLE IF NOT EXISTS plan_versions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    version_no  INTEGER NOT NULL,
    reason      TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    UNIQUE (job_id, version_no)
);

CREATE TABLE IF NOT EXISTS plan_steps (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_version_id INTEGER NOT NULL REFERENCES plan_versions(id) ON DELETE CASCADE,
    job_id          INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    op_no           INTEGER NOT NULL,              -- 同一任务内全局唯一操作号
    ordinal         INTEGER NOT NULL,              -- 版本内顺序
    start_strip     INTEGER NOT NULL,              -- 1-based 含端点
    end_strip       INTEGER NOT NULL,
    seconds         INTEGER NOT NULL CHECK (seconds >= 1),
    move_seconds    INTEGER NOT NULL DEFAULT 2,
    step_total      INTEGER NOT NULL,
    UNIQUE (job_id, op_no)
);

CREATE TABLE IF NOT EXISTS actual_records (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id        INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    op_no         INTEGER NOT NULL,
    start_strip   INTEGER NOT NULL,
    end_strip     INTEGER NOT NULL,
    seconds       INTEGER NOT NULL CHECK (seconds >= 0),
    content_key   TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    UNIQUE (job_id, op_no)
);

-- 药液槽：每槽登记一种尺寸的新配药液可处理的同尺寸相纸张数
CREATE TABLE IF NOT EXISTS tanks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    paper_size    TEXT NOT NULL,
    capacity      INTEGER NOT NULL CHECK (capacity >= 1)
);

-- 下槽批次：整批确认、原子生效；client_key 保证原单重发只扣一次
CREATE TABLE IF NOT EXISTS tank_batches (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    tank_id       INTEGER NOT NULL REFERENCES tanks(id) ON DELETE CASCADE,
    client_key    TEXT NOT NULL UNIQUE,
    sheet_count   INTEGER NOT NULL CHECK (sheet_count >= 1),
    note          TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- 下槽明细：一张相纸至多下槽一次
CREATE TABLE IF NOT EXISTS tank_entries (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    tank_id       INTEGER NOT NULL REFERENCES tanks(id) ON DELETE CASCADE,
    batch_id      INTEGER NOT NULL REFERENCES tank_batches(id) ON DELETE CASCADE,
    job_id        INTEGER NOT NULL UNIQUE REFERENCES jobs(id) ON DELETE CASCADE,
    paper_size    TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_targets_job ON targets(job_id);
CREATE INDEX IF NOT EXISTS idx_plan_versions_job ON plan_versions(job_id);
CREATE INDEX IF NOT EXISTS idx_plan_steps_job ON plan_steps(job_id);
CREATE INDEX IF NOT EXISTS idx_records_job ON actual_records(job_id);
CREATE INDEX IF NOT EXISTS idx_batches_tank ON tank_batches(tank_id);
CREATE INDEX IF NOT EXISTS idx_entries_tank ON tank_entries(tank_id);
CREATE INDEX IF NOT EXISTS idx_entries_batch ON tank_entries(batch_id);
"""


def default_db_path() -> str:
    env_path = os.environ.get("DARKROOM_DB")
    if env_path:
        return os.path.abspath(env_path)
    # app/ 的上一级即项目根目录
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "data", "darkroom.db")


def get_db() -> sqlite3.Connection:
    """每个请求一个连接；使用 autocommit + 显式事务，便于保证登记原子性。"""
    if "db" not in g:
        db_path = current_app.config["DATABASE"]
        conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        g.db = conn
    return g.db


def close_db(_exc: Optional[BaseException] = None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)
    # 兼容在本特性之前创建的数据库：jobs 表可能没有 paper_size 列
    cols = {row["name"] for row in db.execute("PRAGMA table_info(jobs)").fetchall()}
    if "paper_size" not in cols:
        db.execute("ALTER TABLE jobs ADD COLUMN paper_size TEXT NOT NULL DEFAULT '8×10'")
    db.execute("PRAGMA journal_mode = WAL")
