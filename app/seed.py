"""生成两份内置 SQLite 源备份，各含客户表与号码表。

仅在数据目录中尚不存在对应备份时创建；已存在的源备份原样保留，
重新执行该脚本不会覆盖任何已有数据。
"""
import hashlib
import os
import sqlite3

from . import config
from .database import get_conn

CUSTOMERS_PER_BACKUP = 40
# 每个客户 2~3 个号码，号码表通过 customer_code 关联客户表
NUMBERS_PER_CUSTOMER = 3

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS customers (
    customer_code TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    region        TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS phone_numbers (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_code TEXT NOT NULL,
    phone_number  TEXT NOT NULL,
    number_type   TEXT NOT NULL,
    FOREIGN KEY (customer_code) REFERENCES customers(customer_code)
);
"""


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def build_backup(backup_code, index_offset):
    """创建一份备份并返回 (文件路径, sha256)。"""
    path = os.path.join(config.SOURCE_DIR, f"{backup_code}.db")
    if os.path.exists(path):
        return path, _sha256(path)

    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA_SQL)
        customers = []
        numbers = []
        for i in range(CUSTOMERS_PER_BACKUP):
            seq = index_offset + i
            code = f"C{seq:04d}"
            customers.append(
                (code, f"客户{seq:04d}", f"区域{(seq % 5) + 1}",
                 f"2024-{(seq % 12) + 1:02d}-15 10:00:00")
            )
            for n in range(NUMBERS_PER_CUSTOMER):
                numbers.append(
                    (code, f"139{seq:04d}{n:03d}",
                     "mobile" if n == 0 else "backup")
                )
        conn.executemany(
            "INSERT INTO customers(customer_code, name, region, created_at) "
            "VALUES (?, ?, ?, ?)", customers)
        conn.executemany(
            "INSERT INTO phone_numbers(customer_code, phone_number, number_type) "
            "VALUES (?, ?, ?)", numbers)
        conn.commit()
    finally:
        conn.close()

    # 源备份只读，防止任何流程误改
    os.chmod(path, 0o444)
    return path, _sha256(path)


def register_backup(conn, backup_code, path, sha):
    conn.execute(
        "INSERT INTO backups(backup_code, file_path, sha256) VALUES (?, ?, ?) "
        "ON CONFLICT(backup_code) DO UPDATE SET file_path=excluded.file_path, "
        "sha256=excluded.sha256",
        (backup_code, path, sha))


def seed_all():
    """创建并登记两份内置备份。"""
    specs = [
        ("backup_2024q1", 1),   # C0001 .. C0040
        ("backup_2024q2", 41),  # C0041 .. C0080
    ]
    with get_conn() as conn:
        for code, offset in specs:
            path, sha = build_backup(code, offset)
            register_backup(conn, code, path, sha)
        conn.commit()


if __name__ == "__main__":
    # 直接以脚本方式运行时使用（容器入口走 entrypoint.sh 中的函数调用）
    init_db()
    seed_all()
    print("seed completed")
