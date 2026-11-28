"""主备号码库回切演练。

场景：质检号码库临时由备库（standby）接管，主库（primary）恢复后，
要把代班期间在备库上做的号码更正带回主库。

职责：
- 用同一份内置备份准备主、备两套有号码差异的 SQLite 库（幂等、可重复启动）；
- 记录当前在用库；按客户查号、保存整组号码、清空（均落在当前在用库，
  并同步写入更正台账，每个客户只保留最后一次成功保存的整组号码）；
- 回切：只更新接管以来更正过的客户，逐客户写入主库，可在处理部分客户后
  暂缓；暂缓期间备库仍可查号与保存更正，继续后新更正自动纳入本批次；
- 主库写入在同一个事务内完成，全部成功后才把在用库切到主库；
  任何失败（含页面模拟的提交失败）整批回滚主库，备库继续使用，可再次回切；
- 服务重启后沿用最近提交的在用库、号码数据与回切批次状态。
"""
import json
import os
import sqlite3
import threading
import time

from . import config
from .database import get_conn

# 回切批次的活跃态（终态 completed/failed 不参与活跃判定）
ACTIVE_RUN_STATUSES = ("running", "paused", "committing")

# 备库相对内置备份预置的号码差异（接管开始前两库就已存在的差异，
# 用于演练时直观看到主备号码不同）
PRESET_DRIFT = {
    "C0002": [("13800020000", "mobile")],
    "C0005": [("13800050001", "mobile"), ("13800050002", "backup")],
    "C0009": [],  # 备库该客户号码被清空
}


class FailoverError(Exception):
    """参数/状态类错误基类，路由层映射为 4xx。"""


class FailoverValidationError(FailoverError):
    """请求参数非法（400）。"""


class FailoverNotFoundError(FailoverError):
    """目标客户等资源不存在（404）。"""


class FailoverConflictError(FailoverError):
    """当前状态不允许该操作（409）。"""


def _connect(path):
    """打开演练库（主/备）：WAL + 忙等待，保证并发读不阻塞写。"""
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


class FailoverManager:
    def __init__(self):
        # 同一时刻只允许一个回切批次在跑
        self._run_lock = threading.Lock()
        # run_id -> 暂缓事件（set=运行中，clear=请求暂缓）
        self._pause_events = {}
        self._events_guard = threading.Lock()

    # ================= 初始化（幂等） =================
    def ensure_initialized(self):
        """确保主、备演练库与在用库状态存在；已存在则原样保留。"""
        os.makedirs(config.FAILOVER_DIR, exist_ok=True)
        with get_conn() as conn:
            source = conn.execute(
                "SELECT file_path FROM backups WHERE backup_code=?",
                (config.FAILOVER_SOURCE_CODE,)).fetchone()
            if source is None:
                raise RuntimeError(
                    f"内置备份 {config.FAILOVER_SOURCE_CODE} 尚未播种，"
                    "无法构建主备演练库")
            source_path = source["file_path"]

            self._build_pair(source_path, config.PRIMARY_DB, drift=None)
            self._build_pair(source_path, config.STANDBY_DB, drift=PRESET_DRIFT)

            conn.execute(
                "INSERT INTO failover_state(id, active_role, source_code, "
                "primary_path, standby_path) VALUES (1, 'standby', ?, ?, ?) "
                "ON CONFLICT(id) DO NOTHING",
                (config.FAILOVER_SOURCE_CODE,
                 config.PRIMARY_DB, config.STANDBY_DB))
            conn.commit()

    @staticmethod
    def _build_pair(source_path, target_path, drift):
        """从同一份内置备份复制出一套库；已存在则保留现场。"""
        if os.path.exists(target_path):
            return
        tmp_path = target_path + ".tmp"
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        # SQLite 在线备份 API 逐页拷贝，保证得到结构与数据一致的独立库
        src = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
        dst = sqlite3.connect(tmp_path)
        try:
            dst.execute("PRAGMA journal_mode=DELETE")
            src.backup(dst)
            if drift:
                # 备库预置号码差异：先删该客户全部号码，再插入备库侧号码
                for code, numbers in drift.items():
                    dst.execute(
                        "DELETE FROM phone_numbers WHERE customer_code=?",
                        (code,))
                    dst.executemany(
                        "INSERT INTO phone_numbers(customer_code, "
                        "phone_number, number_type) VALUES (?, ?, ?)",
                        [(code, num, ntype) for num, ntype in numbers])
            dst.commit()
        finally:
            dst.close()
            src.close()
        os.replace(tmp_path, target_path)
        # 演练库需要可写（备库要接收更正、主库要接收回切），区别于只读源备份
        os.chmod(target_path, 0o644)

    # ================= 启动恢复 =================
    def recover_on_startup(self):
        """进程重启后：未结束的回切批次标记失败。

        主库上的事务随进程死亡已被 SQLite 自动回滚（整批撤销语义不变）；
        在用库角色不改动，号码与更正台账全部持久化，沿用重启前现场。
        """
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT id FROM failback_runs WHERE status IN (?, ?, ?)",
                ACTIVE_RUN_STATUSES).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE failback_runs SET status='failed', "
                    "pause_requested=0, error=? WHERE id=?",
                    ("服务重启，回切中断，主库未提交任何更新，可再次发起回切",
                     row["id"]))
            conn.commit()
        with self._events_guard:
            self._pause_events.clear()

    # ================= 状态与查询 =================
    def get_state(self):
        with get_conn() as conn:
            st = conn.execute(
                "SELECT * FROM failover_state WHERE id=1").fetchone()
            if st is None:
                return {"initialized": False}
            state = {
                "initialized": True,
                "active_role": st["active_role"],
                "active_db": (st["primary_path"] if st["active_role"] == "primary"
                              else st["standby_path"]),
                "primary_path": st["primary_path"],
                "standby_path": st["standby_path"],
                "source_code": st["source_code"],
                "updated_at": st["updated_at"],
            }
            corrections = [dict(r) for r in conn.execute(
                "SELECT customer_code, numbers_json, is_clear, "
                "updated_count, updated_at FROM number_corrections "
                "ORDER BY id")]
            run = conn.execute(
                "SELECT * FROM failback_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
        for c in corrections:
            c["numbers"] = json.loads(c.pop("numbers_json"))
        state["corrections"] = corrections
        state["run"] = self._run_to_dict(run) if run else None
        return state

    @staticmethod
    def _run_to_dict(row):
        total = row["total_items"] or 0
        applied = row["applied_items"] or 0
        return {
            "id": row["id"],
            "status": row["status"],
            "simulate_fail": bool(row["simulate_fail"]),
            "total_items": total,
            "applied_items": applied,
            "progress_pct": round(applied * 100.0 / total, 1) if total else 0.0,
            "error": row["error"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
        }

    def _active_role(self, conn):
        st = conn.execute(
            "SELECT active_role FROM failover_state WHERE id=1").fetchone()
        if st is None:
            raise FailoverConflictError("演练库尚未初始化")
        return st["active_role"]

    def query_customer(self, customer_code):
        """在当前在用库按客户查号。"""
        customer_code = (customer_code or "").strip()
        if not customer_code:
            raise FailoverValidationError("客户编号不能为空")
        with get_conn() as conn:
            role = self._active_role(conn)
            path = (config.PRIMARY_DB if role == "primary"
                    else config.STANDBY_DB)
        db = _connect(path)
        try:
            customer = db.execute(
                "SELECT customer_code, name, region, created_at "
                "FROM customers WHERE customer_code=?",
                (customer_code,)).fetchone()
            if customer is None:
                raise FailoverNotFoundError(f"在用库中不存在客户 {customer_code}")
            numbers = [dict(r) for r in db.execute(
                "SELECT phone_number, number_type FROM phone_numbers "
                "WHERE customer_code=? ORDER BY id", (customer_code,))]
        finally:
            db.close()
        return {
            "active_role": role,
            "customer": dict(customer),
            "numbers": numbers,
        }

    # ================= 保存整组号码 / 清空 =================
    def save_numbers(self, customer_code, numbers, clear=False):
        """在当前在用库整组替换客户号码，并登记/更新更正台账。

        clear=True 或 numbers 为空表示清空该客户号码；
        台账始终保存最后一次成功保存的整组号码（含清空标记）。
        """
        customer_code = (customer_code or "").strip()
        if not customer_code:
            raise FailoverValidationError("客户编号不能为空")
        if not clear:
            numbers = self._normalize_numbers(numbers)

        with get_conn() as conn:
            role = self._active_role(conn)
            path = (config.PRIMARY_DB if role == "primary"
                    else config.STANDBY_DB)

        db = _connect(path)
        try:
            # 客户必须存在于在用库（主备两库客户表一致，均来自同一份备份）
            exists = db.execute(
                "SELECT 1 FROM customers WHERE customer_code=? LIMIT 1",
                (customer_code,)).fetchone()
            if exists is None:
                raise FailoverNotFoundError(f"在用库中不存在客户 {customer_code}")

            # 整组替换：先删后插，单事务提交
            db.execute("BEGIN")
            db.execute(
                "DELETE FROM phone_numbers WHERE customer_code=?",
                (customer_code,))
            if not clear:
                db.executemany(
                    "INSERT INTO phone_numbers(customer_code, phone_number, "
                    "number_type) VALUES (?, ?, ?)",
                    [(customer_code, n["phone_number"], n["number_type"])
                     for n in numbers])
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

        payload = [] if clear else numbers
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO number_corrections(customer_code, numbers_json, "
                "is_clear, updated_count, updated_at) VALUES (?, ?, ?, 1, "
                "datetime('now')) ON CONFLICT(customer_code) DO UPDATE SET "
                "numbers_json=excluded.numbers_json, is_clear=excluded.is_clear, "
                "updated_count=number_corrections.updated_count+1, "
                "updated_at=datetime('now')",
                (customer_code, json.dumps(payload, ensure_ascii=False),
                 1 if clear else 0))
            conn.commit()
        return {"active_role": role, "customer_code": customer_code,
                "numbers": payload, "is_clear": clear}

    @staticmethod
    def _normalize_numbers(numbers):
        if not isinstance(numbers, list):
            raise FailoverValidationError("号码必须以列表形式提交")
        if not numbers:
            raise FailoverValidationError("号码为空时请使用“清空该客户号码”操作")
        if len(numbers) > config.MAX_NUMBER_GROUP:
            raise FailoverValidationError(
                f"单组号码不能超过 {config.MAX_NUMBER_GROUP} 个")
        cleaned = []
        seen = set()
        for item in numbers:
            if not isinstance(item, dict):
                raise FailoverValidationError("每个号码项需包含 phone_number 与 number_type")
            phone = str(item.get("phone_number") or "").strip()
            ntype = str(item.get("number_type") or "").strip()
            if not phone:
                raise FailoverValidationError("号码不能为空")
            if not ntype:
                raise FailoverValidationError("号码类型不能为空")
            if phone in seen:
                raise FailoverValidationError(f"组内号码重复：{phone}")
            seen.add(phone)
            cleaned.append({"phone_number": phone, "number_type": ntype})
        return cleaned

    # ================= 回切：开始 / 暂缓 / 继续 =================
    def start_failback(self, simulate_fail=False):
        """发起一次回切批次；已有活跃批次时拒绝。"""
        with self._run_lock:
            with get_conn() as conn:
                role = self._active_role(conn)
                if role == "primary":
                    raise FailoverConflictError("当前已在用主库，无需回切")
                active = conn.execute(
                    "SELECT id FROM failback_runs WHERE status IN (?, ?, ?)",
                    ACTIVE_RUN_STATUSES).fetchone()
                if active:
                    raise FailoverConflictError("已有进行中的回切批次，请先暂缓/继续或等待结束")
                corrections = conn.execute(
                    "SELECT customer_code, numbers_json, is_clear "
                    "FROM number_corrections").fetchall()
                if not corrections:
                    raise FailoverConflictError(
                        "接管以来尚无号码更正，没有需要带回主库的内容")
                cur = conn.execute(
                    "INSERT INTO failback_runs(status, pause_requested, "
                    "simulate_fail, total_items, applied_items) "
                    "VALUES ('running', 0, ?, 0, 0)",
                    (1 if simulate_fail else 0,))
                run_id = cur.lastrowid
                conn.executemany(
                    "INSERT INTO failback_items(run_id, customer_code, "
                    "numbers_json, is_clear, status) VALUES (?, ?, ?, ?, 'pending')",
                    [(run_id, r["customer_code"], r["numbers_json"],
                      r["is_clear"]) for r in corrections])
                conn.execute(
                    "UPDATE failback_runs SET total_items=? WHERE id=?",
                    (len(corrections), run_id))
                conn.commit()

            event = threading.Event()
            event.set()
            with self._events_guard:
                self._pause_events[run_id] = event
            thread = threading.Thread(
                target=self._run_failback, args=(run_id,),
                name=f"failback-{run_id}", daemon=True)
            thread.start()
            return run_id

    def pause_failback(self, run_id):
        with get_conn() as conn:
            run = conn.execute(
                "SELECT * FROM failback_runs WHERE id=?", (run_id,)).fetchone()
            if run is None:
                raise FailoverNotFoundError("回切批次不存在")
            if run["status"] not in ("running", "paused"):
                raise FailoverConflictError(f"批次当前状态 {run['status']}，不可暂缓")
            if run["pause_requested"] or run["status"] == "paused":
                raise FailoverConflictError("批次已处于暂缓流程中，请勿重复暂缓")
            conn.execute(
                "UPDATE failback_runs SET pause_requested=1 WHERE id=?",
                (run_id,))
            conn.commit()
        event = self._get_event(run_id)
        if event is not None:
            event.clear()

    def resume_failback(self, run_id):
        with get_conn() as conn:
            run = conn.execute(
                "SELECT * FROM failback_runs WHERE id=?", (run_id,)).fetchone()
            if run is None:
                raise FailoverNotFoundError("回切批次不存在")
            if run["status"] not in ("paused", "running"):
                raise FailoverConflictError(f"批次当前状态 {run['status']}，不可继续")
            if not run["pause_requested"]:
                raise FailoverConflictError("批次未暂缓，无需继续")
            conn.execute(
                "UPDATE failback_runs SET pause_requested=0, status='running' "
                "WHERE id=?", (run_id,))
            conn.commit()
        event = self._get_event(run_id)
        if event is not None:
            event.set()

    def _get_event(self, run_id):
        with self._events_guard:
            return self._pause_events.get(run_id)

    # ================= 回切后台主流程 =================
    def _run_failback(self, run_id):
        """整批在主库的单个事务内完成：失败即 rollback，绝不留半批数据。"""
        primary = _connect(config.PRIMARY_DB)
        platform = get_conn()
        try:
            primary.execute("BEGIN IMMEDIATE")
            while True:
                # 刷新平台库读快照，读取暂缓期间新增/更新的更正
                platform.commit()

                # 把台账中新出现、或在本批次应用后又被重新保存的客户补齐
                self._refresh_items(platform, run_id)

                item = platform.execute(
                    "SELECT * FROM failback_items WHERE run_id=? AND "
                    "status='pending' ORDER BY id LIMIT 1",
                    (run_id,)).fetchone()
                if item is None:
                    break  # 全部处理完，进入提交/切换阶段

                # 客户边界检查暂缓事件：暂缓后不再写主库
                event = self._get_event(run_id)
                if event is not None and not event.is_set():
                    self._wait_if_paused(run_id, event, platform)

                numbers = json.loads(item["numbers_json"])
                primary.execute(
                    "DELETE FROM phone_numbers WHERE customer_code=?",
                    (item["customer_code"],))
                if not item["is_clear"]:
                    primary.executemany(
                        "INSERT INTO phone_numbers(customer_code, "
                        "phone_number, number_type) VALUES (?, ?, ?)",
                        [(item["customer_code"], n["phone_number"],
                          n["number_type"]) for n in numbers])
                # 主库事务保持打开；先登记明细进度（平台库独立事务）
                platform.execute(
                    "UPDATE failback_items SET status='applied', "
                    "applied_at=datetime('now') WHERE id=?", (item["id"],))
                platform.execute(
                    "UPDATE failback_runs SET applied_items=("
                    "SELECT COUNT(*) FROM failback_items WHERE run_id=? "
                    "AND status='applied') WHERE id=?", (run_id, run_id))
                platform.commit()

                # 逐客户停顿，留出“部分更正后暂缓”的操作窗口。
                # 注意不能用 event.wait(timeout=...)：事件处于 set（运行态）时
                # 会立即返回，起不到减速作用；这里纯睡眠，暂缓由上方的事件检查负责。
                if config.FAILOVER_BATCH_DELAY:
                    time.sleep(config.FAILOVER_BATCH_DELAY)

            # ---- 提交阶段：模拟失败或真实异常都整批撤销主库更新 ----
            platform.execute(
                "UPDATE failback_runs SET status='committing' WHERE id=?",
                (run_id,))
            platform.commit()

            simulate = platform.execute(
                "SELECT simulate_fail FROM failback_runs WHERE id=?",
                (run_id,)).fetchone()["simulate_fail"]
            if simulate:
                raise RuntimeError("模拟回切提交失败（故障注入）")

            primary.commit()  # 主库整批提交：要么全部生效，要么全部不生效

            # 主库已生效，查询与后续写入一同切到主库
            platform.execute(
                "UPDATE failover_state SET active_role='primary', "
                "updated_at=datetime('now') WHERE id=1")
            platform.execute(
                "UPDATE failback_runs SET status='completed', "
                "pause_requested=0, finished_at=datetime('now') WHERE id=?",
                (run_id,))
            platform.commit()
        except Exception as exc:
            # 整批撤销：主库事务回滚后，切换前的所有写入全部消失
            primary.rollback()
            platform.rollback()
            platform.execute(
                "UPDATE failback_runs SET status='failed', pause_requested=0, "
                "error=?, finished_at=datetime('now') WHERE id=?",
                (f"回切失败，主库更新已整批撤销，备库继续在用：{exc}", run_id))
            # 明细状态回退为 pending，便于再次回切时整组重放
            platform.execute(
                "UPDATE failback_items SET status='pending', applied_at=NULL "
                "WHERE run_id=? AND status='applied'", (run_id,))
            platform.execute(
                "UPDATE failback_runs SET applied_items=0 WHERE id=?",
                (run_id,))
            platform.commit()
        finally:
            primary.close()
            platform.close()
            with self._events_guard:
                self._pause_events.pop(run_id, None)

    def _refresh_items(self, platform, run_id):
        """把暂缓期间的台账变化纳入当前批次。

        - 台账新增的客户：补一条 pending 明细，total_items 同步增加；
        - 已应用后又被重新保存（含清空）的客户：按最后一次成功保存的
          整组号码重置为 pending，再次写入主库。
        """
        rows = platform.execute(
            "SELECT c.customer_code, c.numbers_json, c.is_clear, i.id AS item_id, "
            "i.numbers_json AS item_numbers, i.is_clear AS item_is_clear "
            "FROM number_corrections c JOIN failback_items i "
            "ON i.customer_code=c.customer_code AND i.run_id=?",
            (run_id,)).fetchall()
        inserted = 0
        for r in rows:
            if (r["item_numbers"] != r["numbers_json"]
                    or r["item_is_clear"] != r["is_clear"]):
                # 台账整组与批次快照不一致（暂缓期间被重新保存/清空）：
                # 按最后一次成功保存的整组刷新；已应用的重置为 pending 再次写入
                platform.execute(
                    "UPDATE failback_items SET numbers_json=?, is_clear=?, "
                    "status='pending', applied_at=NULL WHERE id=?",
                    (r["numbers_json"], r["is_clear"], r["item_id"]))
        # 台账中存在、但批次明细完全缺失的客户（JOIN 不会返回），单独补齐
        missing = platform.execute(
            "SELECT c.customer_code, c.numbers_json, c.is_clear "
            "FROM number_corrections c WHERE NOT EXISTS (SELECT 1 FROM "
            "failback_items i WHERE i.run_id=? AND i.customer_code=c.customer_code)",
            (run_id,)).fetchall()
        for r in missing:
            platform.execute(
                "INSERT INTO failback_items(run_id, customer_code, "
                "numbers_json, is_clear, status) VALUES (?, ?, ?, ?, 'pending')",
                (run_id, r["customer_code"], r["numbers_json"], r["is_clear"]))
            inserted += 1
        if inserted:
            platform.execute(
                "UPDATE failback_runs SET total_items=total_items+? WHERE id=?",
                (inserted, run_id))
        else:
            platform.execute(
                "UPDATE failback_runs SET total_items=("
                "SELECT COUNT(*) FROM failback_items WHERE run_id=?) WHERE id=?",
                (run_id, run_id))
        platform.commit()

    def _wait_if_paused(self, run_id, event, platform):
        """客户边界阻塞等待继续；状态只在工作线程切换，保证暂缓后不写主库。"""
        platform.execute(
            "UPDATE failback_runs SET status='paused' WHERE id=?", (run_id,))
        platform.commit()
        while not event.wait(timeout=0.5):
            # 暂缓期间心跳，并持续把新更正纳入批次（界面可见总数变化）
            self._refresh_items(platform, run_id)
            platform.execute(
                "UPDATE failback_runs SET status='paused' WHERE id=?",
                (run_id,))
            platform.commit()
        platform.execute(
            "UPDATE failback_runs SET status='running' WHERE id=?", (run_id,))
        platform.commit()


failover_manager = FailoverManager()
