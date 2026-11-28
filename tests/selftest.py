"""端到端自测（不依赖 pytest，直接 python tests/selftest.py 运行）。

覆盖：
1. 两份源备份的结构与数据、源备份只读且内容永不变化；
2. 生成中暂停：进度冻结；继续后正常发布，可下载且通过完整性校验；
3. 已注销客户及其号码不出现在交付文件中；
4. 发布后再注销：仍含该客户的交付立即停供、旧下载链接拒绝、其他文件照常可取；
5. 生成失败不发布半成品，可用原备份重新生成成功；
6. 服务重启恢复：中断任务标记 failed；
7. 重复暂停/继续等冲突操作返回 409。
"""
import hashlib
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
import warnings

warnings.simplefilter("ignore", ResourceWarning)

# 隔离的数据目录必须在导入应用配置前设置好
TMP_DATA = tempfile.mkdtemp(prefix="delivery_selftest_")
os.environ["DATA_DIR"] = TMP_DATA
os.environ["BATCH_SIZE"] = "10"
os.environ["BATCH_DELAY"] = "0.05"
os.environ["FAIL_POINT"] = "none"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config  # noqa: E402
from app import create_app  # noqa: E402
from app.database import get_conn  # noqa: E402
from app.engine import manager  # noqa: E402

# 让模块级目录配置跟随环境变量
config.DATA_DIR = TMP_DATA
config.SOURCE_DIR = os.path.join(TMP_DATA, "sources")
config.DELIVERY_DIR = os.path.join(TMP_DATA, "deliveries")
config.TMP_DIR = os.path.join(TMP_DATA, "tmp")
config.PLATFORM_DB = os.path.join(TMP_DATA, "platform.db")
for d in (config.SOURCE_DIR, config.DELIVERY_DIR, config.TMP_DIR):
    os.makedirs(d, exist_ok=True)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def wait_status(client, job_id, targets, timeout=30):
    """轮询任务直到进入目标状态集合。"""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        st = client.get("/api/state").get_json()
        job = next(j for j in st["jobs"] if j["id"] == job_id)
        last = job
        if job["status"] in targets:
            return job
        time.sleep(0.1)
    raise AssertionError(f"任务 {job_id} 未在 {timeout}s 内进入 {targets}，最后状态 {last}")


def get_job(job_id):
    with get_conn() as conn:
        return dict(conn.execute(
            "SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())


def wait_no_active_jobs(client, backup_id, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = client.get("/api/state").get_json()
        active = [j for j in st["jobs"]
                  if j["backup_id"] == backup_id and
                  j["status"] in ("running", "paused", "publishing")]
        if not active:
            return
        time.sleep(0.1)
    raise AssertionError(f"备份 {backup_id} 的任务长时间未结束")


class DeliverySelfTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(seed=True)
        cls.client = cls.app.test_client()
        st = cls.client.get("/api/state").get_json()
        cls.backups = {b["backup_code"]: b for b in st["backups"]}
        cls.assertEqualOrdered = None  # noqa (占位，保持方法风格统一)
        cls.source_hashes = {
            code: sha256_file(b["file_path"])
            for code, b in cls.backups.items()}

    # ---------- 1. 源备份结构 ----------
    def test_01_source_backups(self):
        self.assertEqual(set(self.backups), {"backup_2024q1", "backup_2024q2"})
        for code, b in self.backups.items():
            path = b["file_path"]
            self.assertTrue(os.path.exists(path))
            # 源备份只读
            self.assertEqual(os.stat(path).st_mode & 0o222, 0,
                             f"{code} 应为只读文件")
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'")}
            self.assertEqual(tables, {"customers", "phone_numbers"})
            n_cust = conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
            n_num = conn.execute(
                "SELECT COUNT(*) FROM phone_numbers").fetchone()[0]
            self.assertEqual(n_cust, 40)
            self.assertEqual(n_num, 120)
            conn.close()

    # ---------- 2. 暂停 / 继续 ----------
    def test_02_pause_and_resume(self):
        bid = self.backups["backup_2024q1"]["id"]
        job_id = self.client.post("/api/jobs", json={"backup_id": bid}).get_json()["job_id"]

        # 等任务真正开始处理后发暂停信号，并等待工作线程在批次边界暂停
        paused = False
        deadline = time.time() + 10
        while time.time() < deadline:
            job = get_job(job_id)
            if job["processed"] > 0 and job["status"] == "running":
                r = self.client.post(f"/api/jobs/{job_id}/pause")
                self.assertEqual(r.status_code, 200)
                paused = True
                break
            time.sleep(0.05)
        self.assertTrue(paused, "未能在任务开始后暂停")

        # 状态由工作线程在批次边界切换为 paused；切换后保证不再写入
        job = wait_status(self.client, job_id, {"paused"})
        frozen = job["processed"]
        self.assertGreater(frozen, 0)
        # 暂停期间进度必须冻结
        time.sleep(1.0)
        job = get_job(job_id)
        self.assertEqual(job["status"], "paused")
        self.assertEqual(job["processed"], frozen, "暂停期间进度发生变化")

        # 已暂停再次暂停 -> 409（当前状态 paused 不可重复暂停）
        r = self.client.post(f"/api/jobs/{job_id}/pause")
        self.assertEqual(r.status_code, 409)

        r = self.client.post(f"/api/jobs/{job_id}/resume")
        self.assertEqual(r.status_code, 200)
        # 任务可能很快跑完；仅在仍处于 running 时校验“重复继续”冲突
        job = get_job(job_id)
        if job["status"] == "running":
            r = self.client.post(f"/api/jobs/{job_id}/resume")
            self.assertEqual(r.status_code, 409)

        job = wait_status(self.client, job_id, {"published"})
        self.assertEqual(job["progress_pct"], 100.0)
        self.assertIsNotNone(job["download_url"])

        # 下载交付文件并校验内容
        r = self.client.get(job["download_url"])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.mimetype, "application/x-sqlite3")
        delivered = os.path.join(TMP_DATA, "downloaded_1.db")
        payload = r.data
        checksum_header = r.headers["X-Content-SHA256"]
        r.close()
        with open(delivered, "wb") as f:
            f.write(payload)
        self.assertEqual(hashlib.sha256(payload).hexdigest(), checksum_header)
        conn = sqlite3.connect(delivered)
        self.assertEqual(
            conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 40)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM phone_numbers").fetchone()[0], 120)
        conn.close()
        self.__class__.job1 = job_id
        self.__class__.job1_url = job["download_url"]

    # ---------- 3. 发布时剔除已注销客户 ----------
    def test_03_exclude_deregistered_on_publish(self):
        # 在生成前登记注销 C0010
        r = self.client.post("/api/deregister",
                             json={"customer_code": "C0010"})
        self.assertEqual(r.status_code, 200)

        bid = self.backups["backup_2024q1"]["id"]
        job_id = self.client.post(
            "/api/jobs", json={"backup_id": bid}).get_json()["job_id"]
        job = wait_status(self.client, job_id, {"published"})

        path = get_job(job_id)["file_path"]
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        cust_codes = {r[0] for r in conn.execute(
            "SELECT customer_code FROM customers")}
        num_codes = {r[0] for r in conn.execute(
            "SELECT DISTINCT customer_code FROM phone_numbers")}
        self.assertNotIn("C0010", cust_codes)
        self.assertNotIn("C0010", num_codes)
        self.assertEqual(len(cust_codes), 39)
        # 号码数 = 39 客户 * 3
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM phone_numbers").fetchone()[0], 117)
        conn.close()
        self.__class__.job2 = job_id
        self.__class__.job2_url = job["download_url"]

        # 源备份未被改动
        for code, b in self.backups.items():
            self.assertEqual(sha256_file(b["file_path"]),
                             self.source_hashes[code],
                             f"源备份 {code} 内容发生变化")

    # ---------- 3b. 生成进行中注销：发布前二次剔除 ----------
    def test_03b_deregister_during_generation(self):
        bid = self.backups["backup_2024q2"]["id"]
        job_id = self.client.post(
            "/api/jobs", json={"backup_id": bid}).get_json()["job_id"]

        # 任务开始拷贝后、发布前登记注销 C0055
        fired = False
        deadline = time.time() + 10
        while time.time() < deadline:
            job = get_job(job_id)
            if 0 < job["processed"] < job["total_rows"] and \
                    job["status"] in ("running", "paused"):
                r = self.client.post("/api/deregister",
                                     json={"customer_code": "C0055"})
                self.assertEqual(r.status_code, 200)
                fired = True
                break
            time.sleep(0.05)
        self.assertTrue(fired, "未能在生成过程中插入注销")

        job = wait_status(self.client, job_id, {"published"})
        path = get_job(job_id)["file_path"]
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            codes = {r[0] for r in conn.execute(
                "SELECT customer_code FROM customers")}
            num_codes = {r[0] for r in conn.execute(
                "SELECT DISTINCT customer_code FROM phone_numbers")}
            self.assertNotIn("C0055", codes)
            self.assertNotIn("C0055", num_codes)
            self.assertEqual(len(codes), 39)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM phone_numbers").fetchone()[0],
                117)
            self.assertEqual(
                conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            conn.close()

        # job_customers 中也不应再出现 C0055，后续注销不会误判
        with get_conn() as pc:
            hit = pc.execute(
                "SELECT COUNT(*) FROM job_customers WHERE job_id=? "
                "AND customer_code='C0055'", (job_id,)).fetchone()[0]
            self.assertEqual(hit, 0)
            total = pc.execute(
                "SELECT COUNT(*) FROM job_customers WHERE job_id=?",
                (job_id,)).fetchone()[0]
            self.assertEqual(total, 39)

    # ---------- 4. 发布后注销：立即停供，旧链接拒绝，其他照常 ----------
    def test_04_revoke_after_publish(self):
        # 前置状态：
        # - job1 在 test_03 注销 C0010 时已被连带停供（其包含 C0010）；
        # - job2 发布时已剔除 C0010，但仍包含 C0007，当前为 published。
        self.assertEqual(get_job(self.job1)["status"], "revoked")
        self.assertEqual(get_job(self.job2)["status"], "published")

        # 先在另一备份生成一份“干净”的已发布交付（不含 q1 客户编号）
        bid_q2 = self.backups["backup_2024q2"]["id"]
        job3 = self.client.post(
            "/api/jobs", json={"backup_id": bid_q2}).get_json()["job_id"]
        job3_info = wait_status(self.client, job3, {"published"})
        self.__class__.job3 = job3
        self.__class__.job3_url = job3_info["download_url"]

        # 发布后再注销 C0007：只有仍含该客户且仍在供的 job2 被立即停供
        r = self.client.post("/api/deregister",
                             json={"customer_code": "C0007"})
        self.assertEqual(r.status_code, 200)
        revoked = set(r.get_json()["revoked_jobs"])
        self.assertEqual(revoked, {self.job2})

        # job2 旧下载链接必须拒绝（令牌已清空 -> 404）
        r2 = self.client.get(self.job2_url)
        self.assertIn(r2.status_code, (404, 410))
        # 早已停供的 job1 旧链接同样拒绝
        r1 = self.client.get(self.job1_url)
        self.assertIn(r1.status_code, (404, 410))

        # 平台库状态
        for jid in (self.job1, self.job2):
            job = get_job(jid)
            self.assertEqual(job["status"], "revoked")
            self.assertIsNone(job["download_token"])

        # 其他交付文件照常可取：job3 不受影响（C0055 已在 test_03b 注销，
        # 该 q2 交付发布时已剔除 C0055，故为 39 客户/117 号码）
        r = self.client.get(self.job3_url)
        self.assertEqual(r.status_code, 200)
        payload = r.data
        r.close()
        conn = sqlite3.connect(":memory:")
        conn.deserialize(payload)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 39)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM phone_numbers").fetchone()[0],
            117)
        conn.close()

    # ---------- 5. 失败不发布半成品 + 重新生成 ----------
    def test_05_failure_publishes_nothing_and_retry(self):
        config.FAIL_POINT = "numbers"
        try:
            bid = self.backups["backup_2024q1"]["id"]
            resp = self.client.post("/api/jobs", json={"backup_id": bid})
            if resp.status_code == 409:
                # 等待同备份前序任务彻底结束后再建故障任务
                wait_no_active_jobs(self.client, bid)
                resp = self.client.post("/api/jobs", json={"backup_id": bid})
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
            job_id = resp.get_json()["job_id"]
            job = wait_status(self.client, job_id, {"failed"})
            self.assertIn("模拟故障", job["error"] or "")
            row = get_job(job_id)
            self.assertIsNone(row["file_path"])
            self.assertIsNone(row["download_token"])
            # 临时半成品已清理
            leftovers = [f for f in os.listdir(config.TMP_DIR)
                         if f.startswith(f"delivery_job{job_id}_")]
            self.assertEqual(leftovers, [])
            # 失败任务没有可下载链接
            self.assertIsNone(job["download_url"])
        finally:
            config.FAIL_POINT = "none"

        # 用原备份重新生成 -> 成功，且注销客户仍被剔除
        bid = self.backups["backup_2024q1"]["id"]
        wait_no_active_jobs(self.client, bid)
        resp = self.client.post("/api/jobs", json={"backup_id": bid})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        new_id = resp.get_json()["job_id"]
        job = wait_status(self.client, new_id, {"published"})
        path = get_job(new_id)["file_path"]
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        codes = {r[0] for r in conn.execute(
            "SELECT customer_code FROM customers")}
        self.assertNotIn("C0007", codes)
        self.assertNotIn("C0010", codes)
        self.assertEqual(len(codes), 38)
        conn.close()
        r = self.client.get(job["download_url"])
        self.assertEqual(r.status_code, 200)
        r.close()

    # ---------- 6. 重启恢复 ----------
    def test_06_restart_recovery(self):
        # 人为制造一个 running 任务记录，模拟进程崩溃
        bid = self.backups["backup_2024q2"]["id"]
        with get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO jobs(backup_id, status, phase, file_path) "
                "VALUES (?, 'running', 'customers', ?)",
                (bid, os.path.join(config.TMP_DIR, "stale.db")))
            stale_id = cur.lastrowid
            conn.commit()
        with open(os.path.join(config.TMP_DIR, "stale.db"), "wb") as f:
            f.write(b"partial")
        manager.recover_on_startup()
        row = get_job(stale_id)
        self.assertEqual(row["status"], "failed")
        self.assertIn("重启", row["error"])
        self.assertFalse(os.path.exists(
            os.path.join(config.TMP_DIR, "stale.db")))

    # ---------- 7. 校验类与并发类边界 ----------
    def test_07_boundaries(self):
        # 不存在的客户（指定备份校验）-> 404
        r = self.client.post("/api/deregister",
                             json={"customer_code": "C9999",
                                   "backup_id": self.backups["backup_2024q1"]["id"]})
        self.assertEqual(r.status_code, 404)

        # 重复注销同一客户是幂等的
        r = self.client.post("/api/deregister",
                             json={"customer_code": "C0010"})
        self.assertEqual(r.status_code, 200)

        # 随机 token 下载 -> 404
        r = self.client.get("/download/does-not-exist-token")
        self.assertEqual(r.status_code, 404)
        r.close()

        # job3 仍然可下载（其他文件照常可取）
        r = self.client.get(self.job3_url)
        self.assertEqual(r.status_code, 200)
        r.close()

        # 对已发布任务执行暂停 -> 409
        r = self.client.post(f"/api/jobs/{self.job3}/pause")
        self.assertEqual(r.status_code, 409)

        # 同一备份重复创建活跃任务 -> 409
        bid = self.backups["backup_2024q2"]["id"]
        first = self.client.post("/api/jobs", json={"backup_id": bid}).get_json()["job_id"]
        r = self.client.post("/api/jobs", json={"backup_id": bid})
        self.assertEqual(r.status_code, 409)
        wait_status(self.client, first, {"published"})

        # 源备份全部保持只读且哈希不变
        for code, b in self.backups.items():
            self.assertEqual(os.stat(b["file_path"]).st_mode & 0o222, 0)
            self.assertEqual(sha256_file(b["file_path"]),
                             self.source_hashes[code])

    @classmethod
    def tearDownClass(cls):
        # 等待可能仍在运行的守护线程结束
        time.sleep(0.5)
        shutil.rmtree(TMP_DATA, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
