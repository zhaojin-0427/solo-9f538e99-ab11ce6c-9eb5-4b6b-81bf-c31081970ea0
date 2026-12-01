"""药液槽（下槽登记）端到端测试：Flask test client + 临时 SQLite。

覆盖需求中的关键场景：
* 建槽（页面表单 + JSON API）、容量/尺寸校验；
* 相纸补足后整批下槽成功，余量实时核减；
* 未补足 / 已超量 / 非本槽尺寸 / 已下槽 / 超余量 -> 整批退回，槽账余量不变；
* 原单重发（同一 client_key）返回原批，只扣一次；不同 client_key 再发被拒；
* 已下槽的纸补记实曝变超量 -> 槽账标出供挑出，已耗药液照计、余量不回补；
* 任务页展示下槽信息；重启（新连接/新应用）后仍可按槽查批次与余量；
* 旧数据库（无 jobs.paper_size 列）启动时自动迁移。
"""

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402


class TankTestBase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="darkroom-tank-")
        self.db_path = os.path.join(self.tmpdir, "tank.db")
        self.app = create_app({"TESTING": True, "DATABASE": self.db_path})
        self.client = self.app.test_client()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def create_job(self, targets, paper_size=None):
        body = {"targets": targets}
        if paper_size is not None:
            body["paper_size"] = paper_size
        resp = self.client.post("/api/jobs", json=body)
        self.assertEqual(resp.status_code, 201, resp.get_data(as_text=True))
        return resp.get_json()["job_id"]

    def complete_job(self, job_id, seconds):
        """对 [x,x,x] 形式的等目标任务用一条 1-3 条记录补足。"""
        resp = self.client.post(
            f"/api/jobs/{job_id}/records",
            json={"op_no": 1, "start": 1, "end": 3, "seconds": seconds},
        )
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertEqual(resp.get_json()["job_status"], "completed")

    def spoil_job(self, job_id, seconds):
        resp = self.client.post(
            f"/api/jobs/{job_id}/records",
            json={"op_no": 1, "start": 1, "end": 3, "seconds": seconds},
        )
        self.assertEqual(resp.get_json()["job_status"], "spoiled")

    def create_tank(self, paper_size="8×10", capacity=10):
        resp = self.client.post(
            "/api/tanks", json={"paper_size": paper_size, "capacity": capacity}
        )
        self.assertEqual(resp.status_code, 201, resp.get_data(as_text=True))
        body = resp.get_json()
        return body["tank_id"], body["state"]

    def confirm(self, tank_id, job_ids, client_key=None, note=None):
        body = {"job_ids": job_ids}
        if client_key is not None:
            body["client_key"] = client_key
        if note is not None:
            body["note"] = note
        return self.client.post(f"/api/tanks/{tank_id}/confirm", json=body)

    def tank_state(self, tank_id):
        resp = self.client.get(f"/api/tanks/{tank_id}")
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()["state"]

    def db_query(self, sql, args=()):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()


class TankCrudTests(TankTestBase):
    def test_create_tank_api_and_list(self):
        tank_id, state = self.create_tank("4×5", 20)
        self.assertEqual(tank_id, 1)
        self.assertEqual(state["paper_size"], "4×5")
        self.assertEqual(state["capacity"], 20)
        self.assertEqual(state["remaining"], 20)
        self.assertEqual(state["used"], 0)
        self.assertFalse(state["exhausted"])

        listing = self.client.get("/api/tanks").get_json()["tanks"]
        self.assertEqual(len(listing), 1)
        self.assertEqual(listing[0]["remaining"], 20)

    def test_create_tank_validation(self):
        for bad_body in (
            {"paper_size": "3×3", "capacity": 5},      # 不支持的尺寸
            {"paper_size": "8×10", "capacity": 0},      # 容量 0
            {"paper_size": "8×10", "capacity": -2},     # 负容量
            {"paper_size": "8×10", "capacity": "x"},    # 非整数
            {"capacity": 5},                            # 缺尺寸 -> 默认尺寸仍应成功，故单独处理
        ):
            if "paper_size" not in bad_body:
                continue
            resp = self.client.post("/api/tanks", json=bad_body)
            self.assertEqual(resp.status_code, 400, (bad_body, resp.get_data(as_text=True)))

        # 缺尺寸时回落默认尺寸
        ok = self.client.post("/api/tanks", json={"capacity": 5})
        self.assertEqual(ok.status_code, 201)
        self.assertEqual(ok.get_json()["state"]["paper_size"], "8×10")

    def test_create_tank_via_html_form(self):
        resp = self.client.post(
            "/tanks", data={"paper_size": "5×7", "capacity": "8"}, follow_redirects=False
        )
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/tanks/1", resp.headers["Location"])

        page = self.client.get("/tanks/1").get_data(as_text=True)
        self.assertIn("5×7", page)
        self.assertIn("还能显影", page)
        self.assertIn(">8<", page)  # 容量数字

    def test_tank_404(self):
        self.assertEqual(self.client.get("/api/tanks/999").status_code, 404)
        self.assertEqual(self.client.get("/tanks/999").status_code, 404)
        resp = self.confirm(999, [1], client_key="k")
        self.assertEqual(resp.status_code, 404)


class HappyPathTests(TankTestBase):
    def test_full_batch_deducts_remaining(self):
        j1 = self.create_job([2, 2, 2])
        j2 = self.create_job([3, 3, 3])
        self.complete_job(j1, 2)
        self.complete_job(j2, 3)
        tank_id, _ = self.create_tank("8×10", 10)

        resp = self.confirm(tank_id, [j1, j2], client_key="key-abc")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        body = resp.get_json()
        self.assertEqual(body["outcome"], "confirmed")
        self.assertEqual(body["batch"]["sheet_count"], 2)
        self.assertEqual(body["client_key"], "key-abc")

        state = self.tank_state(tank_id)
        self.assertEqual(state["used"], 2)
        self.assertEqual(state["remaining"], 8)
        self.assertEqual(state["batch_count"], 1)
        self.assertEqual(len(state["batches"][0]["entries"]), 2)
        self.assertEqual(state["spoiled_dipped"], [])
        # 两张纸均不再是可下槽候选
        cand = {c["job_id"]: c for c in state["candidates"]}
        self.assertTrue(all(not cand[j]["eligible"] and cand[j]["dipped"] for j in (j1, j2)))

        # SQLite 核对
        entries = self.db_query("SELECT job_id, tank_id, batch_id FROM tank_entries ORDER BY job_id")
        self.assertEqual([e["job_id"] for e in entries], [j1, j2])
        self.assertEqual(self.db_query("SELECT sheet_count FROM tank_batches")[0]["sheet_count"], 2)

    def test_drain_tank_to_zero(self):
        tank_id, _ = self.create_tank("8×10", 2)
        jobs = []
        for _ in range(2):
            j = self.create_job([1, 1, 1])
            self.complete_job(j, 1)
            jobs.append(j)
        self.assertEqual(self.confirm(tank_id, jobs, client_key="k1").status_code, 200)
        state = self.tank_state(tank_id)
        self.assertEqual(state["remaining"], 0)
        self.assertTrue(state["exhausted"])

    def test_html_confirm_flow(self):
        j = self.create_job([2, 2, 2])
        self.complete_job(j, 2)
        tank_id, _ = self.create_tank("8×10", 5)
        page = self.client.get(f"/tanks/{tank_id}").get_data(as_text=True)
        self.assertIn('name="client_key"', page)
        self.assertIn(f'value="{j}"', page)

        resp = self.client.post(
            f"/tanks/{tank_id}/confirm",
            data={"client_key": "web-key-1", "job_ids": [str(j)]},
            follow_redirects=True,
        )
        text = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("已确认下槽", text)
        self.assertIn("剩余 4 张", text)


class RejectTests(TankTestBase):
    def _two_completed(self):
        j1 = self.create_job([2, 2, 2])
        j2 = self.create_job([2, 2, 2])
        self.complete_job(j1, 2)
        self.complete_job(j2, 2)
        return j1, j2

    def test_reject_not_completed(self):
        j = self.create_job([2, 2, 2])  # active，未补足
        tank_id, _ = self.create_tank("8×10", 10)
        resp = self.confirm(tank_id, [j], client_key="k")
        self.assertEqual(resp.status_code, 409)
        body = resp.get_json()
        self.assertEqual(body["outcome"], "rejected")
        self.assertIn("尚未补足", body["error"])
        self.assertIn("整批下槽退回", body["error"])
        self.assertEqual(self.tank_state(tank_id)["used"], 0)

    def test_reject_spoiled(self):
        j = self.create_job([2, 2, 2])
        self.spoil_job(j, 3)
        tank_id, _ = self.create_tank("8×10", 10)
        resp = self.confirm(tank_id, [j], client_key="k")
        self.assertEqual(resp.status_code, 409)
        self.assertIn("超量", resp.get_json()["error"])
        self.assertEqual(self.tank_state(tank_id)["used"], 0)

    def test_reject_size_mismatch(self):
        j = self.create_job([2, 2, 2], paper_size="4×5")
        self.complete_job(j, 2)
        tank_id, _ = self.create_tank("8×10", 10)  # 不同尺寸
        resp = self.confirm(tank_id, [j], client_key="k")
        self.assertEqual(resp.status_code, 409)
        self.assertIn("尺寸", resp.get_json()["error"])
        # 该纸根本不出现在本槽候选里
        self.assertEqual(self.tank_state(tank_id)["candidates"], [])

    def test_reject_already_dipped(self):
        j1, j2 = self._two_completed()
        tank_id, _ = self.create_tank("8×10", 10)
        self.assertEqual(self.confirm(tank_id, [j1], client_key="k1").status_code, 200)
        # j1 再次下槽（换新单），整批退回
        resp = self.confirm(tank_id, [j1, j2], client_key="k2")
        self.assertEqual(resp.status_code, 409)
        self.assertIn("已下过槽", resp.get_json()["error"])
        # 整批原子：j2 也没有被扣
        self.assertEqual(self.tank_state(tank_id)["used"], 1)

    def test_reject_over_remaining_is_atomic(self):
        j1, j2 = self._two_completed()
        tank_id, _ = self.create_tank("8×10", 1)  # 容量只有 1
        resp = self.confirm(tank_id, [j1, j2], client_key="k")
        self.assertEqual(resp.status_code, 409)
        self.assertIn("超过该槽当前余量 1 张", resp.get_json()["error"])
        state = self.tank_state(tank_id)
        self.assertEqual(state["used"], 0)
        self.assertEqual(state["remaining"], 1)
        self.assertEqual(state["batch_count"], 0)
        self.assertEqual(self.db_query("SELECT COUNT(*) AS c FROM tank_entries")[0]["c"], 0)

    def test_reject_missing_and_duplicate_selection(self):
        tank_id, _ = self.create_tank("8×10", 5)
        # 未勾选
        resp = self.confirm(tank_id, [], client_key="k")
        self.assertEqual(resp.status_code, 400)
        # 同批重复勾选同一张
        j = self.create_job([2, 2, 2])
        self.complete_job(j, 2)
        resp = self.confirm(tank_id, [j, j], client_key="k2")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("重复勾选", resp.get_json()["error"])
        # 不存在的相纸
        resp = self.confirm(tank_id, [999], client_key="k3")
        self.assertEqual(resp.status_code, 409)
        self.assertIn("不存在", resp.get_json()["error"])

    def test_rejected_html_flashes_and_keeps_ledger(self):
        j = self.create_job([2, 2, 2])  # 未补足
        tank_id, _ = self.create_tank("8×10", 5)
        resp = self.client.post(
            f"/tanks/{tank_id}/confirm",
            data={"client_key": "wk", "job_ids": [str(j)]},
            follow_redirects=True,
        )
        text = resp.get_data(as_text=True)
        self.assertIn("下槽退回", text)
        self.assertIn("尚未补足", text)
        self.assertIn("还能显影", text)
        self.assertEqual(self.tank_state(tank_id)["remaining"], 5)


class IdempotencyTests(TankTestBase):
    def test_resend_same_order_returns_same_batch_once(self):
        j1 = self.create_job([2, 2, 2])
        j2 = self.create_job([3, 3, 3])
        self.complete_job(j1, 2)
        self.complete_job(j2, 3)
        tank_id, _ = self.create_tank("8×10", 10)

        first = self.confirm(tank_id, [j1, j2], client_key="idem-key")
        self.assertEqual(first.status_code, 200)
        first_batch_id = first.get_json()["batch"]["id"]

        # 原单重发（同 key、同内容）
        second = self.confirm(tank_id, [j1, j2], client_key="idem-key")
        self.assertEqual(second.status_code, 200)
        body = second.get_json()
        self.assertEqual(body["outcome"], "duplicate_batch")
        self.assertEqual(body["batch"]["id"], first_batch_id)
        self.assertIn("只扣一次", body["message"])

        state = self.tank_state(tank_id)
        self.assertEqual(state["used"], 2)            # 没有重复扣减
        self.assertEqual(state["batch_count"], 1)
        self.assertEqual(
            self.db_query("SELECT COUNT(*) AS c FROM tank_batches")[0]["c"], 1
        )
        self.assertEqual(
            self.db_query("SELECT COUNT(*) AS c FROM tank_entries")[0]["c"], 2
        )

    def test_same_key_different_tank_rejected(self):
        j = self.create_job([2, 2, 2])
        self.complete_job(j, 2)
        t1, _ = self.create_tank("8×10", 5)
        t2, _ = self.create_tank("8×10", 5)
        self.assertEqual(self.confirm(t1, [j], client_key="shared").status_code, 200)
        resp = self.confirm(t2, [j], client_key="shared")
        self.assertEqual(resp.status_code, 409)
        self.assertIn("已用于药液槽", resp.get_json()["error"])
        self.assertEqual(self.tank_state(t2)["used"], 0)


class BackfillCollisionTests(TankTestBase):
    def test_dipped_paper_spoiled_by_backfill_is_flagged(self):
        # 两张相纸补足后整批下槽
        j1 = self.create_job([2, 2, 2])
        j2 = self.create_job([2, 2, 2])
        self.complete_job(j1, 2)
        self.complete_job(j2, 2)
        tank_id, _ = self.create_tank("8×10", 10)
        self.assertEqual(
            self.confirm(tank_id, [j1, j2], client_key="k").status_code, 200
        )
        self.assertEqual(self.tank_state(tank_id)["remaining"], 8)

        # 补记一条实曝，让 j1 超量（目标 2，再照 1 秒 -> 3）
        resp = self.client.post(
            f"/api/jobs/{j1}/records",
            json={"op_no": 2, "start": 1, "end": 1, "seconds": 1},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["job_status"], "spoiled")

        # 刷新槽账：标出 j1 供挑出；已耗药液照计、余量不回补
        state = self.tank_state(tank_id)
        self.assertEqual([x["job_id"] for x in state["spoiled_dipped"]], [j1])
        self.assertEqual(state["used"], 2)
        self.assertEqual(state["remaining"], 8)
        batch_entry = next(
            e for b in state["batches"] for e in b["entries"] if e["job_id"] == j1
        )
        self.assertTrue(batch_entry["spoiled"])

        # 槽账页与任务页都有挑出提示
        tank_page = self.client.get(f"/tanks/{tank_id}").get_data(as_text=True)
        self.assertIn("请工位挑出", tank_page)
        self.assertIn(f"相纸 #{j1}", tank_page)
        job_page = self.client.get(f"/jobs/{j1}").get_data(as_text=True)
        self.assertIn("已下槽且现已超量", job_page)
        self.assertIn(f'href="/tanks/{tank_id}"', job_page)
        self.assertIn("槽余量不回补", job_page)

    def test_confirm_then_backfill_blocked_from_second_dip(self):
        # 下槽 -> 补记超量 -> 该纸不能再次下槽（即使换新单）
        j = self.create_job([2, 2, 2])
        self.complete_job(j, 2)
        tank_id, _ = self.create_tank("8×10", 10)
        self.confirm(tank_id, [j], client_key="k1")
        self.client.post(
            f"/api/jobs/{j}/records",
            json={"op_no": 2, "start": 1, "end": 1, "seconds": 1},
        )
        resp = self.confirm(tank_id, [j], client_key="k2")
        self.assertEqual(resp.status_code, 409)
        msg = resp.get_json()["error"]
        # 同时命中“已下槽”与“已超量”，整批退回，余量不变
        self.assertIn("已下过槽", msg)
        self.assertIn("超量", msg)
        self.assertEqual(self.tank_state(tank_id)["used"], 1)


class ConcurrencyTests(TankTestBase):
    def test_parallel_confirms_respect_remaining(self):
        import threading

        # 容量 1 的槽，两张可下槽纸，两个线程同时确认各一张 -> 只成一张
        j1 = self.create_job([1, 1, 1])
        j2 = self.create_job([1, 1, 1])
        self.complete_job(j1, 1)
        self.complete_job(j2, 1)
        tank_id, _ = self.create_tank("8×10", 1)

        results = {}

        def worker(which, job_id, key):
            resp = self.confirm(tank_id, [job_id], client_key=key)
            results[which] = (resp.status_code, resp.get_json())

        t1 = threading.Thread(target=worker, args=("a", j1, "c1"))
        t2 = threading.Thread(target=worker, args=("b", j2, "c2"))
        t1.start(); t2.start(); t1.join(); t2.join()

        statuses = sorted(code for code, _ in results.values())
        self.assertEqual(statuses, [200, 409], results)
        state = self.tank_state(tank_id)
        self.assertEqual(state["used"], 1)
        self.assertEqual(state["remaining"], 0)
        self.assertEqual(state["batch_count"], 1)
        # 被退回的那张原因里带余量说明
        rejected = next(b for code, b in results.values() if code == 409)
        self.assertIn("余量", rejected["error"])


class PersistenceTests(TankTestBase):
    def test_state_survives_app_restart(self):
        j = self.create_job([2, 2, 2])
        self.complete_job(j, 2)
        tank_id, _ = self.create_tank("8×10", 3)
        self.confirm(tank_id, [j], client_key="persist-key")

        # 用同一数据库文件重新 create_app，模拟进程重启
        del self.app
        app2 = create_app({"TESTING": True, "DATABASE": self.db_path})
        client2 = app2.test_client()
        state = client2.get(f"/api/tanks/{tank_id}").get_json()["state"]
        self.assertEqual(state["capacity"], 3)
        self.assertEqual(state["used"], 1)
        self.assertEqual(state["remaining"], 2)
        self.assertEqual(state["batches"][0]["client_key"], "persist-key")
        self.assertEqual(state["batches"][0]["entries"][0]["job_id"], j)
        self.app = app2  # teardown 用


class SchemaMigrationTests(TankTestBase):
    def test_legacy_db_without_paper_size_migrates(self):
        # 先让应用建出当前库，再手工模拟“旧库”：删库后用精简旧 schema 重建
        del self.app
        os.remove(self.db_path)
        for suffix in ("-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                    strip_count INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    spoil_detail TEXT,
                    finished_at TEXT
                );
                CREATE TABLE targets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER NOT NULL,
                    strip_index INTEGER NOT NULL, target_seconds INTEGER NOT NULL
                );
                CREATE TABLE plan_versions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER NOT NULL,
                    version_no INTEGER NOT NULL, reason TEXT NOT NULL, created_at TEXT
                );
                CREATE TABLE plan_steps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, plan_version_id INTEGER NOT NULL,
                    job_id INTEGER NOT NULL, op_no INTEGER NOT NULL, ordinal INTEGER NOT NULL,
                    start_strip INTEGER NOT NULL, end_strip INTEGER NOT NULL,
                    seconds INTEGER NOT NULL, move_seconds INTEGER NOT NULL,
                    step_total INTEGER NOT NULL
                );
                CREATE TABLE actual_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER NOT NULL,
                    op_no INTEGER NOT NULL, start_strip INTEGER NOT NULL,
                    end_strip INTEGER NOT NULL, seconds INTEGER NOT NULL,
                    content_key TEXT NOT NULL, created_at TEXT
                );
                INSERT INTO jobs (strip_count, status) VALUES (3, 'active');
                """
            )
            conn.commit()
        finally:
            conn.close()

        self.app = create_app({"TESTING": True, "DATABASE": self.db_path})
        self.client = self.app.test_client()
        # 迁移后旧任务拿到默认尺寸
        state = self.client.get("/api/jobs/1").get_json()["state"]
        self.assertEqual(state["job"]["paper_size"], "8×10")
        # 新特性表可用
        tank_id, _ = self.create_tank("8×10", 5)
        self.assertEqual(tank_id, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
