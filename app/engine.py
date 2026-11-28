"""交付文件生成引擎。

职责：
- 以源备份（只读）为基础生成交付 SQLite，剔除已注销客户及其号码；
- 生成可在中途暂停/继续，进度持久化到平台库；
- 发布前再次核对注销名单，原子落盘，失败不留下半成品；
- 客户注销时，将仍包含该客户的已发布交付立即停供并作废旧下载链接。
"""
import hashlib
import os
import secrets
import sqlite3
import threading

from . import config
from .database import get_conn, placeholders

# 任务终态与活跃态
ACTIVE_STATUSES = ("running", "paused", "publishing")
TERMINAL_STATUSES = ("published", "failed", "revoked")


class JobManager:
    def __init__(self):
        # 每个备份一把创建锁：同一备份同时只允许一个生成任务
        self._backup_locks = {}
        self._backup_locks_guard = threading.Lock()
        # job_id -> 暂停事件（set=运行中，clear=请求暂停）
        self._pause_events = {}
        self._events_guard = threading.Lock()

    # ---------- 启动恢复 ----------
    def recover_on_startup(self):
        """服务重启后，未完成的任务一律标记失败，半成品临时文件清理。"""
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT id, file_path FROM jobs WHERE status IN (?, ?, ?)",
                ACTIVE_STATUSES).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE jobs SET status='failed', phase='aborted', "
                    "error=? WHERE id=?",
                    ("服务重启，任务中断，可使用原备份重新生成", row["id"]))
                tmp = row["file_path"]
                if tmp and os.path.exists(tmp):
                    self._safe_remove(tmp)
            conn.commit()

    def _backup_lock(self, backup_id):
        with self._backup_locks_guard:
            if backup_id not in self._backup_locks:
                self._backup_locks[backup_id] = threading.Lock()
            return self._backup_locks[backup_id]

    def _get_event(self, job_id):
        with self._events_guard:
            return self._pause_events.get(job_id)

    # ---------- 创建任务 ----------
    def create_job(self, backup_id):
        """创建生成任务并启动后台线程。同备份已有活跃任务时拒绝。"""
        lock = self._backup_lock(backup_id)
        with lock:
            with get_conn() as conn:
                backup = conn.execute(
                    "SELECT * FROM backups WHERE id=?", (backup_id,)).fetchone()
                if backup is None:
                    raise LookupError("备份不存在")
                active = conn.execute(
                    "SELECT id FROM jobs WHERE backup_id=? AND status IN (?, ?, ?)",
                    (backup_id,) + ACTIVE_STATUSES).fetchone()
                if active:
                    raise RuntimeError("该备份已有进行中的生成任务")
                cur = conn.execute(
                    "INSERT INTO jobs(backup_id, status, phase) "
                    "VALUES (?, 'running', 'customers')", (backup_id,))
                job_id = cur.lastrowid
                conn.commit()

            event = threading.Event()
            event.set()
            with self._events_guard:
                self._pause_events[job_id] = event

            thread = threading.Thread(
                target=self._run_job, args=(job_id, backup["file_path"]),
                name=f"job-{job_id}", daemon=True)
            thread.start()
            return job_id

    # ---------- 暂停 / 继续 ----------
    def pause_job(self, job_id):
        with get_conn() as conn:
            job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job is None:
                raise LookupError("任务不存在")
            if job["status"] not in ("running", "paused"):
                raise RuntimeError(f"当前状态 {job['status']} 不可暂停")
            if job["pause_requested"] or job["status"] == "paused":
                raise RuntimeError("任务已处于暂停流程中，请勿重复暂停")
            # 落持久标志并发信号；status 由工作线程在下一批边界切换，
            # 避免“界面已暂停但线程仍在写入”的竞态
            conn.execute(
                "UPDATE jobs SET pause_requested=1, "
                "updated_at=datetime('now') WHERE id=?", (job_id,))
            conn.commit()
            event = self._get_event(job_id)
            if event is not None:
                event.clear()

    def resume_job(self, job_id):
        with get_conn() as conn:
            job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job is None:
                raise LookupError("任务不存在")
            if job["status"] not in ("paused", "running"):
                raise RuntimeError(f"当前状态 {job['status']} 不可继续")
            if not job["pause_requested"]:
                raise RuntimeError("任务未暂停，无需继续")
            conn.execute(
                "UPDATE jobs SET pause_requested=0, status='running', "
                "updated_at=datetime('now') WHERE id=?", (job_id,))
            conn.commit()
        event = self._get_event(job_id)
        if event is not None:
            event.set()

    # ---------- 注销 ----------
    def deregister_customer(self, customer_code, backup_id=None):
        """登记注销，并立即停供所有仍包含该客户的已发布交付。

        旧下载链接通过清空 download_token 作废；文件状态置为 revoked，
        下载接口对 revoked 任务拒绝服务。其他交付不受影响。
        """
        customer_code = customer_code.strip()
        if not customer_code:
            raise ValueError("客户编号不能为空")

        with get_conn() as conn:
            # 若指定了备份，先确认该客户确实存在于该源备份（autocommit 下
            # 该查询拿到的是最新快照）
            if backup_id is not None:
                backup = conn.execute(
                    "SELECT file_path FROM backups WHERE id=?",
                    (backup_id,)).fetchone()
                if backup is None:
                    raise LookupError("备份不存在")
                if not self._customer_exists(backup["file_path"], customer_code):
                    raise LookupError("该备份中不存在此客户编号")

            # 结束上面 SELECT 隐式开启的读事务，以最新 WAL 快照开始写事务，
            # 确保能读到生成线程已提交的 job_customers 等数据
            conn.commit()
            conn.execute(
                "INSERT INTO deregistered_customers(customer_code) VALUES (?) "
                "ON CONFLICT(customer_code) DO NOTHING", (customer_code,))

            revoked = conn.execute(
                "SELECT j.id FROM jobs j JOIN job_customers jc "
                "ON jc.job_id = j.id WHERE j.status='published' "
                "AND jc.customer_code=?", (customer_code,)).fetchall()
            for row in revoked:
                conn.execute(
                    "UPDATE jobs SET status='revoked', download_token=NULL, "
                    "error=?, updated_at=datetime('now') WHERE id=?",
                    (f"客户 {customer_code} 已注销，交付停供", row["id"]))
            conn.commit()
            return [r["id"] for r in revoked]

    @staticmethod
    def _customer_exists(source_path, customer_code):
        src = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
        try:
            row = src.execute(
                "SELECT 1 FROM customers WHERE customer_code=? LIMIT 1",
                (customer_code,)).fetchone()
            return row is not None
        except sqlite3.Error:
            return False
        finally:
            src.close()

    # ---------- 后台生成主流程 ----------
    def _run_job(self, job_id, source_path):
        tmp_path = os.path.join(
            config.TMP_DIR, f"delivery_job{job_id}_{os.getpid()}.db")
        conn = get_conn()
        try:
            # 刷新快照：确保看到本任务创建前其他连接已提交的注销记录（WAL 隔离）
            conn.commit()
            deregistered = [
                r["customer_code"] for r in conn.execute(
                    "SELECT customer_code FROM deregistered_customers")]
            self._copy_database(job_id, source_path, tmp_path,
                                deregistered, conn)
            self._publish(job_id, source_path, tmp_path, conn)
        except Exception as exc:  # 任何异常都不允许发布半成品
            conn.rollback()
            conn.execute(
                "UPDATE jobs SET status='failed', error=?, "
                "updated_at=datetime('now') WHERE id=?",
                (f"生成失败：{exc}", job_id))
            conn.commit()
            self._safe_remove(tmp_path)
        finally:
            conn.close()
            with self._events_guard:
                self._pause_events.pop(job_id, None)

    def _wait_if_paused(self, job_id, event, conn):
        """每批处理前调用：暂停信号有效时阻塞，直到收到继续信号。

        状态切换只在这里（工作线程、批次边界）发生，保证暂停后不再写入。
        """
        if event.is_set():
            return
        conn.execute(
            "UPDATE jobs SET status='paused', updated_at=datetime('now') "
            "WHERE id=?", (job_id,))
        conn.commit()
        while not event.wait(timeout=0.5):
            # 暂停期间保持心跳，便于界面观察“已暂停”状态
            conn.execute(
                "UPDATE jobs SET updated_at=datetime('now') WHERE id=?",
                (job_id,))
            conn.commit()
        conn.execute(
            "UPDATE jobs SET status='running', updated_at=datetime('now') "
            "WHERE id=?", (job_id,))
        conn.commit()

    def _copy_database(self, job_id, source_path, tmp_path, deregistered, conn):
        if os.path.exists(tmp_path):
            self._safe_remove(tmp_path)

        src = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
        src.row_factory = sqlite3.Row
        dst = sqlite3.connect(tmp_path)
        # 使用回滚日志模式，保证交付目录最终只有一个 .db 文件
        dst.execute("PRAGMA journal_mode=DELETE")
        dst.execute("PRAGMA foreign_keys=ON")
        try:
            tables = src.execute(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
            for table in tables:
                dst.execute(table["sql"])
            dst.commit()

            # 总行数（剔除注销客户）用于进度展示
            total = 0
            for table in tables:
                total += self._count_rows(src, table["name"], deregistered)
            conn.execute(
                "UPDATE jobs SET total_rows=?, processed=0, "
                "updated_at=datetime('now') WHERE id=?", (total, job_id))
            conn.commit()

            processed = 0
            for idx, table in enumerate(tables):
                name = table["name"]
                phase = "customers" if idx == 0 else "numbers"
                conn.execute(
                    "UPDATE jobs SET phase=?, updated_at=datetime('now') "
                    "WHERE id=?", (phase, job_id))
                conn.commit()

                cols = [r[1] for r in src.execute(
                    f'PRAGMA table_info("{name}")').fetchall()]
                col_sql = ",".join(f'"{c}"' for c in cols)
                has_customer = "customer_code" in cols
                offset = 0
                batch_no = 0
                while True:
                    event = self._get_event(job_id)
                    if event is not None:
                        self._wait_if_paused(job_id, event, conn)

                    where = ""
                    params = []
                    if has_customer and deregistered:
                        where = (f' WHERE "customer_code" NOT IN '
                                 f'({placeholders(deregistered)})')
                        params = list(deregistered)
                    rows = src.execute(
                        f'SELECT {col_sql} FROM "{name}"{where} '
                        f'ORDER BY rowid LIMIT {config.BATCH_SIZE} OFFSET ?',
                        params + [offset]).fetchall()
                    if not rows:
                        break
                    dst.executemany(
                        f'INSERT INTO "{name}"({col_sql}) '
                        f'VALUES ({placeholders(cols)})',
                        [tuple(r) for r in rows])
                    dst.commit()
                    offset += len(rows)
                    processed += len(rows)
                    batch_no += 1
                    conn.execute(
                        "UPDATE jobs SET processed=?, "
                        "updated_at=datetime('now') WHERE id=?",
                        (processed, job_id))
                    conn.commit()

                    # 故障注入：验证失败路径不发布半成品
                    if config.FAIL_POINT == phase and batch_no == 1:
                        raise RuntimeError(
                            f"模拟故障（{phase} 阶段中断）")
                    if config.BATCH_DELAY:
                        event = self._get_event(job_id)
                        if event is not None:
                            event.wait(timeout=config.BATCH_DELAY)
        finally:
            dst.close()
            src.close()

    def _publish(self, job_id, source_path, tmp_path, conn):
        conn.execute(
            "UPDATE jobs SET status='publishing', phase='publish', "
            "updated_at=datetime('now') WHERE id=?", (job_id,))
        conn.commit()

        # 发布前快照：生成期间可能又有客户被注销。
        # 先提交以刷新 WAL 读快照，确保看到其他连接最新提交的注销记录。
        conn.commit()
        deregistered = [
            r["customer_code"] for r in conn.execute(
                "SELECT customer_code FROM deregistered_customers")]

        dst = sqlite3.connect(tmp_path)
        try:
            # 二次剔除：把生成期间新注销的客户从交付文件中删除
            if deregistered:
                marks = placeholders(deregistered)
                dst.execute(
                    f"DELETE FROM phone_numbers WHERE customer_code IN ({marks})",
                    deregistered)
                dst.execute(
                    f"DELETE FROM customers WHERE customer_code IN ({marks})",
                    deregistered)
                dst.commit()
                conn.execute(
                    f"DELETE FROM job_customers WHERE customer_code IN ({marks}) "
                    f"AND job_id=?", deregistered + [job_id])
                conn.commit()

            if config.FAIL_POINT == "verify":
                raise RuntimeError("模拟故障（发布校验阶段中断）")

            # 完整性校验
            integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise RuntimeError(f"交付文件完整性校验失败：{integrity}")

            # 注销名单零残留校验
            for table in ("customers", "phone_numbers"):
                if deregistered:
                    hit = dst.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE customer_code IN "
                        f"({placeholders(deregistered)})", deregistered).fetchone()[0]
                    if hit:
                        raise RuntimeError(
                            f"交付文件 {table} 仍含 {hit} 条已注销客户数据")

            # 行数与源备份（剔除注销后）逐表核对
            src = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
            try:
                for name in ("customers", "phone_numbers"):
                    expected = self._count_rows(src, name, deregistered)
                    actual = dst.execute(
                        f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                    if expected != actual:
                        raise RuntimeError(
                            f"{name} 行数不一致：期望 {expected}，实际 {actual}")
                    if not deregistered:
                        continue
                    leaked = dst.execute(
                        f'SELECT COUNT(*) FROM "{name}" WHERE customer_code IN '
                        f'({placeholders(deregistered)})',
                        deregistered).fetchone()[0]
                    if leaked:
                        raise RuntimeError(f"{name} 存在注销客户残留")
            finally:
                src.close()
            dst.commit()
        finally:
            dst.close()

        # 原子发布：同文件系统内 rename 落盘
        backup = conn.execute(
            "SELECT b.backup_code FROM jobs j JOIN backups b "
            "ON b.id = j.backup_id WHERE j.id=?", (job_id,)).fetchone()
        final_name = f"delivery_{backup['backup_code']}_job{job_id}.db"
        final_path = os.path.join(config.DELIVERY_DIR, final_name)
        os.replace(tmp_path, final_path)
        sha = self._sha256(final_path)
        token = secrets.token_urlsafe(24)

        conn.execute(
            "UPDATE jobs SET status='published', phase='done', "
            "file_path=?, sha256=?, download_token=?, "
            "published_at=datetime('now'), updated_at=datetime('now') "
            "WHERE id=?", (final_path, sha, token, job_id))
        # 记录交付文件实际包含的客户集合（供后续注销停供判定）
        delivered = self._list_customer_codes(final_path)
        conn.executemany(
            "INSERT OR IGNORE INTO job_customers(job_id, customer_code) "
            "VALUES (?, ?)", [(job_id, c) for c in delivered])
        conn.commit()

    # ---------- 查询辅助 ----------
    @staticmethod
    def _count_rows(src, table, deregistered):
        if deregistered and table in ("customers", "phone_numbers"):
            row = src.execute(
                f'SELECT COUNT(*) FROM "{table}" WHERE customer_code NOT IN '
                f'({placeholders(deregistered)})', deregistered).fetchone()
        else:
            row = src.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
        return row[0]

    @staticmethod
    def _list_customer_codes(path):
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return [r[0] for r in db.execute(
                "SELECT customer_code FROM customers ORDER BY customer_code")]
        finally:
            db.close()

    @staticmethod
    def _sha256(path):
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()

    @staticmethod
    def _safe_remove(path):
        try:
            os.remove(path)
        except OSError:
            pass


manager = JobManager()
