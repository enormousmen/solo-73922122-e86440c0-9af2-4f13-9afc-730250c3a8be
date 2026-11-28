"""主备回切演练端到端自测（python tests/failover_selftest.py）。

覆盖需求：
1. 同一份内置备份生成主、备两套有号码差异的 SQLite 库，初始在用备库；
2. 网页 API 按客户查号、保存整组号码、清空，均落在在用库并登记台账；
3. 回切只更新接管以来更正过的客户，按最后一次成功保存的整组号码写入，清空也带回；
4. 回切可在读到部分更正后暂缓；暂缓期间备库仍可查号、保存/清空，
   继续后新更正纳入同一批次，最终主库与备库（在用库）一致；
5. 模拟回切提交失败：主库整批撤销、备库继续在用，可再次回切成功；
6. 主库号码生效时查询与后续写入一同切到主库；
7. 服务重启后沿用最近提交的在用库、号码与回切现场（中断批次标记失败）。
"""
import json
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
TMP_DATA = tempfile.mkdtemp(prefix="failover_selftest_")
os.environ["DATA_DIR"] = TMP_DATA
os.environ["BATCH_SIZE"] = "10"
os.environ["BATCH_DELAY"] = "0.02"
os.environ["FAIL_POINT"] = "none"
os.environ["FAILOVER_BATCH_DELAY"] = "0.1"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config  # noqa: E402
from app import create_app  # noqa: E402
from app.failover import failover_manager, PRESET_DRIFT  # noqa: E402

# 让模块级目录配置跟随环境变量（与 selftest.py 相同的测试隔离方式）
config.DATA_DIR = TMP_DATA
config.SOURCE_DIR = os.path.join(TMP_DATA, "sources")
config.DELIVERY_DIR = os.path.join(TMP_DATA, "deliveries")
config.TMP_DIR = os.path.join(TMP_DATA, "tmp")
config.PLATFORM_DB = os.path.join(TMP_DATA, "platform.db")
config.FAILOVER_DIR = os.path.join(TMP_DATA, "failover")
config.PRIMARY_DB = os.path.join(config.FAILOVER_DIR, "primary.db")
config.STANDBY_DB = os.path.join(config.FAILOVER_DIR, "standby.db")
for d in (config.SOURCE_DIR, config.DELIVERY_DIR, config.TMP_DIR,
          config.FAILOVER_DIR):
    os.makedirs(d, exist_ok=True)


def db_numbers(path, code):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return [(r[0], r[1]) for r in conn.execute(
            "SELECT phone_number, number_type FROM phone_numbers "
            "WHERE customer_code=? ORDER BY id", (code,))]
    finally:
        conn.close()


def wait_run(client, targets, timeout=30):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        run = client.get("/api/failover/state").get_json()["run"]
        last = run
        if run and run["status"] in targets:
            return run
        time.sleep(0.05)
    raise AssertionError(f"回切批次未在 {timeout}s 内进入 {targets}，最后 {last}")


class FailoverSelfTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(seed=True)
        cls.client = cls.app.test_client()
        # 等待守护线程把可能的工作做完
        cls.wait_idle = lambda: time.sleep(0.2)

    # ---------- 1. 初始化：同源、有差异、初始用备库 ----------
    def test_01_pair_initialized_from_same_backup(self):
        st = self.client.get("/api/failover/state").get_json()
        self.assertTrue(st["initialized"])
        self.assertEqual(st["active_role"], "standby")
        self.assertTrue(os.path.exists(config.PRIMARY_DB))
        self.assertTrue(os.path.exists(config.STANDBY_DB))
        self.assertEqual(st["source_code"], "backup_2024q1")

        # 预置差异确实存在于备库，主库保持备份原貌
        for code, numbers in PRESET_DRIFT.items():
            expected = [(n, t) for n, t in numbers]
            self.assertEqual(db_numbers(config.STANDBY_DB, code), expected)
            # 主库仍是源备份里的原始 3 个号码
            primary = db_numbers(config.PRIMARY_DB, code)
            self.assertEqual(len(primary), 3, f"{code} 主库应保持原始 3 号码")
            self.assertNotEqual(primary, expected)

        # 未预置差异的客户两库一致
        self.assertEqual(db_numbers(config.PRIMARY_DB, "C0001"),
                         db_numbers(config.STANDBY_DB, "C0001"))
        # 客户表两库同源
        for path in (config.PRIMARY_DB, config.STANDBY_DB):
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 40)
            conn.close()

        # 演练库可写（区别于只读源备份）
        self.assertTrue(os.access(config.STANDBY_DB, os.W_OK))
        self.assertTrue(os.access(config.PRIMARY_DB, os.W_OK))

        # 重复初始化不覆盖现场
        failover_manager.ensure_initialized()
        self.assertEqual(
            db_numbers(config.STANDBY_DB, "C0002"),
            [(n, t) for n, t in PRESET_DRIFT["C0002"]])

    # ---------- 2. 查号 / 保存整组 / 清空，落在备库并登记台账 ----------
    def test_02_query_save_clear_on_standby(self):
        # 查号：命中备库
        r = self.client.get("/api/failover/customers/C0002")
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertEqual(d["active_role"], "standby")
        self.assertEqual(
            [(n["phone_number"], n["number_type"]) for n in d["numbers"]],
            [("13800020000", "mobile")])

        # 不存在的客户 -> 404
        r = self.client.get("/api/failover/customers/C9999")
        self.assertEqual(r.status_code, 404)

        # 保存整组号码到 C0003（备库），主库此时不应变化
        new_numbers = [
            {"phone_number": "13700030001", "number_type": "mobile"},
            {"phone_number": "13700030002", "number_type": "backup"}]
        before_primary = db_numbers(config.PRIMARY_DB, "C0003")
        r = self.client.post("/api/failover/numbers",
                             json={"customer_code": "C0003",
                                   "numbers": new_numbers})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            [(n["phone_number"], n["number_type"])
             for n in r.get_json()["numbers"]],
            [("13700030001", "mobile"), ("13700030002", "backup")])
        self.assertEqual(db_numbers(config.STANDBY_DB, "C0003"),
                         [("13700030001", "mobile"),
                          ("13700030002", "backup")])
        self.assertEqual(db_numbers(config.PRIMARY_DB, "C0003"),
                         before_primary, "保存只应写在用库（备库），主库不变")

        # 再次保存：整组替换，台账只保留最后一次
        r = self.client.post("/api/failover/numbers", json={
            "customer_code": "C0003",
            "numbers": [{"phone_number": "13700039999", "number_type": "mobile"}]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(db_numbers(config.STANDBY_DB, "C0003"),
                         [("13700039999", "mobile")])

        # 参数校验：空号码保存应提示用清空；重复号码 400
        r = self.client.post("/api/failover/numbers",
                             json={"customer_code": "C0003", "numbers": []})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/failover/numbers", json={
            "customer_code": "C0003",
            "numbers": [{"phone_number": "1", "number_type": "mobile"},
                        {"phone_number": "1", "number_type": "backup"}]})
        self.assertEqual(r.status_code, 400)

        # 清空 C0004（备库）
        r = self.client.post("/api/failover/numbers/clear",
                             json={"customer_code": "C0004"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(db_numbers(config.STANDBY_DB, "C0004"), [])
        self.assertTrue(r.get_json()["is_clear"])
        self.assertEqual(len(db_numbers(config.PRIMARY_DB, "C0004")), 3,
                         "清空只作用于备库，主库保持原样")

        # 台账：C0003 更新次数 2 且只保留最后整组；C0004 标记清空
        st = self.client.get("/api/failover/state").get_json()
        corr = {c["customer_code"]: c for c in st["corrections"]}
        self.assertEqual(corr["C0003"]["updated_count"], 2)
        self.assertEqual(corr["C0003"]["numbers"],
                         [{"phone_number": "13700039999",
                           "number_type": "mobile"}])
        self.assertEqual(corr["C0004"]["is_clear"], True)
        self.assertEqual(corr["C0004"]["numbers"], [])
        # 未更正的客户不在台账
        self.assertNotIn("C0010", corr)

    # ---------- 3. 模拟提交失败：整批撤销，备库继续，可再次回切 ----------
    def test_03_simulated_fail_rolls_back_and_retry(self):
        primary_before = {
            code: db_numbers(config.PRIMARY_DB, code)
            for code in ("C0003", "C0004")}

        r = self.client.post("/api/failover/failback",
                             json={"simulate_fail": True})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        run = wait_run(self.client, {"failed"})
        self.assertIn("模拟", run["error"])
        self.assertEqual(run["simulate_fail"], True)

        # 主库整批撤销：号码与回切前完全一致
        self.assertEqual(db_numbers(config.PRIMARY_DB, "C0003"),
                         primary_before["C0003"])
        self.assertEqual(db_numbers(config.PRIMARY_DB, "C0004"),
                         primary_before["C0004"])

        # 在用库仍是备库，查号仍走备库
        st = self.client.get("/api/failover/state").get_json()
        self.assertEqual(st["active_role"], "standby")
        d = self.client.get("/api/failover/customers/C0003").get_json()
        self.assertEqual(d["active_role"], "standby")

        # 无更正时发起回切 -> 409/400 类错误（这里有更正，验证重复批次冲突路径在后续用例）
        # 再次回切（不模拟失败）应成功
        r = self.client.post("/api/failover/failback",
                             json={"simulate_fail": False})
        self.assertEqual(r.status_code, 200)
        run = wait_run(self.client, {"completed"})
        self.assertEqual(run["status"], "completed")

        # 主库按最后一次成功保存的整组号码更新；清空也带回
        self.assertEqual(db_numbers(config.PRIMARY_DB, "C0003"),
                         [("13700039999", "mobile")])
        self.assertEqual(db_numbers(config.PRIMARY_DB, "C0004"), [])
        # 未更正客户主库不动
        self.assertEqual(len(db_numbers(config.PRIMARY_DB, "C0010")), 3)

    # ---------- 4. 主库生效后查询与后续写入切到主库 ----------
    def test_04_traffic_switches_to_primary(self):
        st = self.client.get("/api/failover/state").get_json()
        self.assertEqual(st["active_role"], "primary")

        d = self.client.get("/api/failover/customers/C0003").get_json()
        self.assertEqual(d["active_role"], "primary")
        self.assertEqual(
            [(n["phone_number"], n["number_type"]) for n in d["numbers"]],
            [("13700039999", "mobile")])

        # 后续写入也走主库：备库不应被改
        standby_before = db_numbers(config.STANDBY_DB, "C0006")
        r = self.client.post("/api/failover/numbers", json={
            "customer_code": "C0006",
            "numbers": [{"phone_number": "13600067777",
                         "number_type": "mobile"}]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["active_role"], "primary")
        self.assertEqual(db_numbers(config.PRIMARY_DB, "C0006"),
                         [("13600067777", "mobile")])
        self.assertEqual(db_numbers(config.STANDBY_DB, "C0006"),
                         standby_before, "已切主库后写入不应再动备库")

        # 已在主库时再次回切 -> 409
        r = self.client.post("/api/failover/failback", json={})
        self.assertEqual(r.status_code, 409)

    # ---------- 5. 暂缓：部分更正后暂停，期间备库可操作，继续后纳入 ----------
    def test_05_pause_resume_with_midway_corrections(self):
        # 全新隔离场景：直接操作底层文件/管理器，把在用库重置回备库演练状态
        # （通过新的应用实例 + 新数据目录实现，避免污染上面的主库态）
        new_data = tempfile.mkdtemp(prefix="failover_pause_")
        os.environ["DATA_DIR"] = new_data
        config.DATA_DIR = new_data
        config.SOURCE_DIR = os.path.join(new_data, "sources")
        config.DELIVERY_DIR = os.path.join(new_data, "deliveries")
        config.TMP_DIR = os.path.join(new_data, "tmp")
        config.PLATFORM_DB = os.path.join(new_data, "platform.db")
        config.FAILOVER_DIR = os.path.join(new_data, "failover")
        config.PRIMARY_DB = os.path.join(config.FAILOVER_DIR, "primary.db")
        config.STANDBY_DB = os.path.join(config.FAILOVER_DIR, "standby.db")
        for d2 in (config.SOURCE_DIR, config.DELIVERY_DIR, config.TMP_DIR,
                   config.FAILOVER_DIR):
            os.makedirs(d2, exist_ok=True)
        # 该场景需要稳定观察“部分应用后暂缓”，调慢逐客户写入节奏
        config.FAILOVER_BATCH_DELAY = 0.6

        app2 = create_app(seed=True)
        client2 = app2.test_client()
        try:
            st = client2.get("/api/failover/state").get_json()
            self.assertEqual(st["active_role"], "standby")

            # 准备 3 个更正客户
            for idx, code in enumerate(("C0001", "C0002", "C0003")):
                r = client2.post("/api/failover/numbers", json={
                    "customer_code": code,
                    "numbers": [{"phone_number": f"135{idx}0000001",
                                 "number_type": "mobile"}]})
                self.assertEqual(r.status_code, 200)

            r = client2.post("/api/failover/failback", json={})
            self.assertEqual(r.status_code, 200)
            run_id = r.get_json()["run_id"]

            # 等至少一个客户应用后暂缓
            paused = False
            deadline = time.time() + 10
            while time.time() < deadline:
                run = client2.get("/api/failover/state").get_json()["run"]
                if run["applied_items"] >= 1 and run["status"] == "running":
                    rr = client2.post(
                        f"/api/failover/failback/{run_id}/pause")
                    self.assertEqual(rr.status_code, 200)
                    paused = True
                    break
                time.sleep(0.02)
            self.assertTrue(paused, "未能在部分更正后暂缓")
            run = wait_run(client2, {"paused"})
            self.assertGreater(run["applied_items"], 0)
            self.assertLess(run["applied_items"], 3)
            frozen = run["applied_items"]
            time.sleep(0.5)
            run = client2.get("/api/failover/state").get_json()["run"]
            self.assertEqual(run["status"], "paused")
            self.assertEqual(run["applied_items"], frozen, "暂缓期间进度必须冻结")

            # 重复暂缓 -> 409
            rr = client2.post(
                f"/api/failover/failback/{run_id}/pause")
            self.assertEqual(rr.status_code, 409)

            # 暂缓期间备库仍可查号、保存与清空
            d = client2.get("/api/failover/customers/C0001").get_json()
            self.assertEqual(d["active_role"], "standby")
            # 新客户更正：应纳入同一批次
            r = client2.post("/api/failover/numbers", json={
                "customer_code": "C0007",
                "numbers": [{"phone_number": "13570000099",
                             "number_type": "backup"}]})
            self.assertEqual(r.status_code, 200)
            # 清空一个新客户
            r = client2.post("/api/failover/numbers/clear",
                             json={"customer_code": "C0008"})
            self.assertEqual(r.status_code, 200)

            # 继续，批次应把 5 个更正全部带回
            rr = client2.post(
                f"/api/failover/failback/{run_id}/resume")
            self.assertEqual(rr.status_code, 200)
            run = wait_run(client2, {"completed"})
            self.assertEqual(run["total_items"], 5)
            self.assertEqual(run["applied_items"], 5)

            # 主库与在用库（切主后）一致，且包含暂缓期间的新更正与清空
            st = client2.get("/api/failover/state").get_json()
            self.assertEqual(st["active_role"], "primary")
            self.assertEqual(db_numbers(config.PRIMARY_DB, "C0007"),
                             [("13570000099", "backup")])
            self.assertEqual(db_numbers(config.PRIMARY_DB, "C0008"), [])
            for idx, code in enumerate(("C0001", "C0002", "C0003")):
                self.assertEqual(db_numbers(config.PRIMARY_DB, code),
                                 [(f"135{idx}0000001", "mobile")])
            # 未更正客户不受影响
            self.assertEqual(len(db_numbers(config.PRIMARY_DB, "C0020")), 3)
        finally:
            shutil.rmtree(new_data, ignore_errors=True)

    # ---------- 6. 重启恢复：在用库与号码沿用，中断批次标记失败 ----------
    def test_06_restart_persistence(self):
        new_data = tempfile.mkdtemp(prefix="failover_restart_")
        os.environ["DATA_DIR"] = new_data
        config.DATA_DIR = new_data
        config.SOURCE_DIR = os.path.join(new_data, "sources")
        config.DELIVERY_DIR = os.path.join(new_data, "deliveries")
        config.TMP_DIR = os.path.join(new_data, "tmp")
        config.PLATFORM_DB = os.path.join(new_data, "platform.db")
        config.FAILOVER_DIR = os.path.join(new_data, "failover")
        config.PRIMARY_DB = os.path.join(config.FAILOVER_DIR, "primary.db")
        config.STANDBY_DB = os.path.join(config.FAILOVER_DIR, "standby.db")
        for d in (config.SOURCE_DIR, config.DELIVERY_DIR, config.TMP_DIR,
                  config.FAILOVER_DIR):
            os.makedirs(d, exist_ok=True)

        app3 = create_app(seed=True)
        client3 = app3.test_client()
        try:
            r = client3.post("/api/failover/numbers", json={
                "customer_code": "C0011",
                "numbers": [{"phone_number": "13911112222",
                             "number_type": "mobile"},
                            {"phone_number": "13911113333",
                             "number_type": "backup"}]})
            self.assertEqual(r.status_code, 200)
            r = client3.post("/api/failover/numbers/clear",
                             json={"customer_code": "C0012"})
            self.assertEqual(r.status_code, 200)

            # 人为插入一个 running 批次，模拟进程在回切中崩溃
            import sqlite3 as _sq
            pc = _sq.connect(config.PLATFORM_DB)
            pc.execute(
                "INSERT INTO failback_runs(status, pause_requested, "
                "simulate_fail, total_items, applied_items) "
                "VALUES ('running', 1, 0, 2, 1)")
            pc.commit()
            pc.close()

            # 重新走一遍应用工厂（模拟重启）：演练库已存在则不重建
            from app.database import init_db
            from app.seed import seed_all
            init_db()
            seed_all()
            failover_manager.ensure_initialized()
            failover_manager.recover_on_startup()

            st = client3.get("/api/failover/state").get_json()
            # 仍在用备库，号码数据沿用
            self.assertEqual(st["active_role"], "standby")
            self.assertEqual(db_numbers(config.STANDBY_DB, "C0011"),
                             [("13911112222", "mobile"),
                              ("13911113333", "backup")])
            self.assertEqual(db_numbers(config.STANDBY_DB, "C0012"), [])
            # 台账仍在
            corr = {c["customer_code"]: c for c in st["corrections"]}
            self.assertEqual(len(corr["C0011"]["numbers"]), 2)
            self.assertTrue(corr["C0012"]["is_clear"])
            # 中断批次被标记失败，主库未被改动
            self.assertEqual(st["run"]["status"], "failed")
            self.assertIn("重启", st["run"]["error"])
            self.assertEqual(len(db_numbers(config.PRIMARY_DB, "C0011")), 3)
            self.assertEqual(len(db_numbers(config.PRIMARY_DB, "C0012")), 3)

            # 可再次回切成功
            r = client3.post("/api/failover/failback", json={})
            self.assertEqual(r.status_code, 200)
            run = wait_run(client3, {"completed"})
            self.assertEqual(run["status"], "completed")
            st = client3.get("/api/failover/state").get_json()
            self.assertEqual(st["active_role"], "primary")
            self.assertEqual(db_numbers(config.PRIMARY_DB, "C0011"),
                             [("13911112222", "mobile"),
                              ("13911113333", "backup")])
            self.assertEqual(db_numbers(config.PRIMARY_DB, "C0012"), [])
        finally:
            shutil.rmtree(new_data, ignore_errors=True)

    @classmethod
    def tearDownClass(cls):
        time.sleep(0.3)
        shutil.rmtree(TMP_DATA, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
