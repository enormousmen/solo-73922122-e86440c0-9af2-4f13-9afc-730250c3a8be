"""平台库初始化与通用数据库辅助函数。"""
import sqlite3

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS backups (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    backup_code TEXT NOT NULL UNIQUE,
    file_path   TEXT NOT NULL,
    sha256      TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 已注销客户（客户编号在两份备份间共享同一身份）
CREATE TABLE IF NOT EXISTS deregistered_customers (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_code      TEXT NOT NULL UNIQUE,
    deregistered_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS jobs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    backup_id     INTEGER NOT NULL REFERENCES backups(id),
    status        TEXT NOT NULL DEFAULT 'running',
    -- running / paused / publishing / published / failed / revoked
    phase         TEXT NOT NULL DEFAULT 'customers',
    pause_requested INTEGER NOT NULL DEFAULT 0,
    total_rows    INTEGER NOT NULL DEFAULT 0,
    processed     INTEGER NOT NULL DEFAULT 0,
    error         TEXT,
    file_path     TEXT,
    sha256        TEXT,
    download_token TEXT UNIQUE,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    published_at  TEXT,
    updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 每个交付文件实际包含的客户集合，供发布后注销时快速判定停供范围
CREATE TABLE IF NOT EXISTS job_customers (
    job_id        INTEGER NOT NULL REFERENCES jobs(id),
    customer_code TEXT NOT NULL,
    PRIMARY KEY (job_id, customer_code)
);

CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_job_customers_code ON job_customers(customer_code);
"""


def get_conn(db_path=config.PLATFORM_DB):
    # 默认 deferred 事务（sqlite3 模块自动 BEGIN）。
    # 注意：事务内读到的是 BEGIN 时刻的 WAL 快照；需要读取其他连接
    # 最新提交的场景（如注销时读取生成线程写入的 job_customers），
    # 要先 commit() 结束旧事务、以新快照开始。
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db():
    with get_conn() as conn:
        conn.executescript(SCHEMA)


def placeholders(items):
    """生成与参数数量匹配的占位符串。"""
    return ",".join("?" for _ in items)
