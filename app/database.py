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

-- ---------- 主备回切演练 ----------
-- 单行表：当前在用库（standby=备库接管中 / primary=已回切到主库）
CREATE TABLE IF NOT EXISTS failover_state (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    active_role   TEXT NOT NULL DEFAULT 'standby',
    source_code   TEXT NOT NULL,
    primary_path  TEXT NOT NULL,
    standby_path  TEXT NOT NULL,
    updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 备库接管以来的号码更正台账：每个客户只保留最后一次成功保存的整组号码
-- numbers_json 为 [] 表示“清空”，回切时也要把主库该客户的号码清空
CREATE TABLE IF NOT EXISTS number_corrections (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_code   TEXT NOT NULL UNIQUE,
    numbers_json    TEXT NOT NULL,
    is_clear        INTEGER NOT NULL DEFAULT 0,
    updated_count   INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 回切批次：一次开始产生一行，可暂缓/继续；失败整批撤销后可再次回切
CREATE TABLE IF NOT EXISTS failback_runs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    status           TEXT NOT NULL DEFAULT 'running',
    -- running / paused / committing / completed / failed
    pause_requested  INTEGER NOT NULL DEFAULT 0,
    simulate_fail    INTEGER NOT NULL DEFAULT 0,
    total_items      INTEGER NOT NULL DEFAULT 0,
    applied_items    INTEGER NOT NULL DEFAULT 0,
    error            TEXT,
    started_at       TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at      TEXT
);

-- 回切明细：批次快照 + 处理中动态补齐（暂缓期间新保存的更正会加入）
CREATE TABLE IF NOT EXISTS failback_items (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id         INTEGER NOT NULL REFERENCES failback_runs(id),
    customer_code  TEXT NOT NULL,
    numbers_json   TEXT NOT NULL,
    is_clear       INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'pending',
    -- pending / applied / failed
    applied_at     TEXT,
    UNIQUE (run_id, customer_code)
);
CREATE INDEX IF NOT EXISTS idx_failback_items_run ON failback_items(run_id, status);
CREATE INDEX IF NOT EXISTS idx_corrections_code ON number_corrections(customer_code);
"""


def get_conn(db_path=None):
    # 默认 deferred 事务（sqlite3 模块自动 BEGIN）。
    # 注意：事务内读到的是 BEGIN 时刻的 WAL 快照；需要读取其他连接
    # 最新提交的场景（如注销时读取生成线程写入的 job_customers），
    # 要先 commit() 结束旧事务、以新快照开始。
    # 路径在调用时读取 config，避免默认参数在导入期固化（测试会切换数据目录）。
    if db_path is None:
        db_path = config.PLATFORM_DB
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
