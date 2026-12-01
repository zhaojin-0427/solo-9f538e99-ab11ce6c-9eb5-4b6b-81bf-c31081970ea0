"""端到端流程测试：Flask test client + 临时 SQLite。

覆盖需求中的关键场景：
* 目标保存与最短排程（HTML 表单 + JSON API）；
* 正常补曝：登记 -> 恰好补足 -> 完成；
* 同号同内容重复提交只记一次（API 与表单两条路径）；
* 同号不同内容退回（409 / 页面“退回”，原记录不变）；
* 误曝超量：记录保留、状态 spoiled、停止新排程、页面提示换纸；
* 每次按实曝重排（部分实曝 / 不同覆盖范围），并可登记原始操作号收尾；
* 页面与静态资源可渲染。
"""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402


class FlowTestBase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="darkroom-test-")
        self.db_path = os.path.join(self.tmpdir, "test-darkroom.db")
        self.app = create_app({"TESTING": True, "DATABASE": self.db_path})
        self.client = self.app.test_client()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def db_rows(self, sql, args=()):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    def create_job_api(self, targets):
        resp = self.client.post("/api/jobs", json={"targets": targets})
        self.assertEqual(resp.status_code, 201, resp.get_data(as_text=True))
        return resp.get_json()["job_id"], resp.get_json()["state"]

    def record_api(self, job_id, payload):
        return self.client.post(f"/api/jobs/{job_id}/records", json=payload)

    def state_api(self, job_id):
        resp = self.client.get(f"/api/jobs/{job_id}")
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()["state"]


class HealthAndPagesTests(FlowTestBase):
    def test_healthz(self):
        resp = self.client.get("/healthz")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["ok"], True)

    def test_pages_render(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        new_page = self.client.get("/jobs/new")
        self.assertEqual(new_page.status_code, 200)
        text = new_page.get_data(as_text=True)
        self.assertIn("录入各条带补光秒数", text)
        self.assertIn('name="targets"', text)
        self.assertIn('id="strip-count"', text)
        css = self.client.get("/static/style.css")
        self.assertEqual(css.status_code, 200)
        js = self.client.get("/static/app.js")
        self.assertEqual(js.status_code, 200)

    def test_404_api_and_page(self):
        resp = self.client.get("/api/jobs/999")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self.client.get("/jobs/999").status_code, 404)


class PlannerApiTests(FlowTestBase):
    def test_preview(self):
        resp = self.client.post("/api/plan/preview", json={"targets": [3, 3, 3]})
        self.assertEqual(resp.status_code, 200)
        plan = resp.get_json()["plan"]
        self.assertEqual(plan["total_seconds"], 5)
        self.assertEqual(len(plan["steps"]), 1)
        self.assertEqual(plan["steps"][0], {
            "start": 1, "end": 3, "length": 3, "seconds": 3,
            "light_seconds": 3, "move_seconds": 2, "step_total": 5, "op_no": 1,
        })

    def test_preview_get(self):
        resp = self.client.get("/api/plan/preview?targets=6,0,6")
        plan = resp.get_json()["plan"]
        self.assertEqual(plan["total_seconds"], 16)
        self.assertEqual([(s["start"], s["end"]) for s in plan["steps"]], [(1, 1), (3, 3)])

    def test_validation_errors(self):
        for bad in ([7], [-1], [], [1] * 7, ["abc"]):
            resp = self.client.post("/api/jobs", json={"targets": bad})
            self.assertEqual(resp.status_code, 400, (bad, resp.get_data(as_text=True)))
        resp = self.client.post("/api/jobs", json={})
        self.assertEqual(resp.status_code, 400)


class NormalExposureTests(FlowTestBase):
    def test_happy_path_api_with_duplicate(self):
        job_id, state = self.create_job_api([2, 2, 2])
        self.assertEqual(state["status"], "active")
        plan = state["current_plan"]
        self.assertEqual(plan["total_seconds"], 4)
        self.assertEqual([(s["op_no"], s["start_strip"], s["end_strip"], s["seconds"])
                          for s in plan["steps"]], [(1, 1, 3, 2)])

        # 正常登记：与计划一致
        resp = self.record_api(job_id, {"op_no": 1, "start": 1, "end": 3, "seconds": 2})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        body = resp.get_json()
        self.assertEqual(body["outcome"], "recorded")
        self.assertEqual(body["job_status"], "completed")

        state = self.state_api(job_id)
        self.assertEqual(state["status"], "completed")
        self.assertEqual([s["state"] for s in state["strips"]], ["done"] * 3)
        self.assertEqual(state["record_count"], 1)
        self.assertEqual(state["records"][0]["matches_plan"], True)

        # 同号同内容重复 -> 幂等，只记一次
        dup = self.record_api(job_id, {"op_no": 1, "strips": [1, 2, 3], "seconds": "2"})
        self.assertEqual(dup.status_code, 200)
        self.assertEqual(dup.get_json()["outcome"], "duplicate")
        self.assertEqual(self.state_api(job_id)["record_count"], 1)

        # 同号不同内容 -> 退回 409，原记录不变
        conflict = self.record_api(job_id, {"op_no": 1, "start": 1, "end": 3, "seconds": 4})
        self.assertEqual(conflict.status_code, 409)
        cbody = conflict.get_json()
        self.assertEqual(cbody["outcome"], "conflict")
        self.assertIn("退回", cbody["message"])
        self.assertEqual(cbody["existing"]["seconds"], 2)
        state = self.state_api(job_id)
        self.assertEqual(state["record_count"], 1)
        self.assertEqual(state["records"][0]["seconds"], 2)
        self.assertEqual(state["status"], "completed")

        # SQLite 层核对
        rows = self.db_rows("SELECT * FROM actual_records WHERE job_id=?", (job_id,))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content_key"], "op1|strips1-3|sec2")

    def test_happy_path_via_html_forms(self):
        # 新建表单：三个 target 输入（同名 targets 多值）+ count
        resp = self.client.post(
            "/jobs",
            data={"count": "3", "targets": ["3", "3", "3"]},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        job_id = int(resp.headers["Location"].rstrip("/").split("/")[-1])

        page = self.client.get(f"/jobs/{job_id}")
        self.assertEqual(page.status_code, 200)
        page_text = page.get_data(as_text=True)
        self.assertIn("总用时 5s", page_text)
        self.assertIn("#1", page_text)

        # 表单登记正常实曝（按计划）
        resp = self.client.post(
            f"/jobs/{job_id}/records",
            data={"op_no": "1", "start": "1", "end": "3", "seconds": "3"},
            follow_redirects=True,
        )
        text = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("任务完成", text)
        self.assertIn("已恰好补足", text)

        # 重复提交 -> 页面提示只记一次
        resp = self.client.post(
            f"/jobs/{job_id}/records",
            data={"op_no": "1", "start": "1", "end": "3", "seconds": "3"},
            follow_redirects=True,
        )
        self.assertIn("同号同内容只记一次", resp.get_data(as_text=True))

        # 冲突提交 -> 页面提示退回，且台账仍是 3 秒
        resp = self.client.post(
            f"/jobs/{job_id}/records",
            data={"op_no": "1", "start": "1", "end": "3", "seconds": "5"},
            follow_redirects=True,
        )
        text = resp.get_data(as_text=True)
        self.assertIn("登记退回", text)
        self.assertIn("有出入", text)
        state = self.state_api(job_id)
        self.assertEqual(state["records"][0]["seconds"], 3)

    def test_form_trailing_blank_rows_trimmed(self):
        # 默认 6 行但只填前 3 条（末尾空行视为未使用）
        resp = self.client.post(
            "/jobs",
            data={"count": "6", "targets": ["2", "2", "2", "", "", ""]},
        )
        self.assertEqual(resp.status_code, 302, resp.get_data(as_text=True)[:500])
        job_id = int(resp.headers["Location"].rstrip("/").split("/")[-1])
        state = self.state_api(job_id)
        self.assertEqual(state["strip_count"], 3)
        self.assertEqual(state["targets"], [2, 2, 2])

    def test_form_middle_blank_rejected(self):
        resp = self.client.post(
            "/jobs",
            data={"count": "3", "targets": ["2", "", "2"]},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("未填写", resp.get_data(as_text=True))

    def test_zero_targets_completed_immediately(self):
        job_id, state = self.create_job_api([0, 0])
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["current_plan"]["steps"], [])
        self.assertEqual(state["current_plan"]["total_seconds"], 0)


class ReplanTests(FlowTestBase):
    def test_replan_after_partial_record_then_original_op(self):
        job_id, state = self.create_job_api([6, 0, 6])
        self.assertEqual(
            [(s["op_no"], s["start_strip"], s["end_strip"], s["seconds"])
             for s in state["current_plan"]["steps"]],
            [(1, 1, 1, 6), (2, 3, 3, 6)],
        )
        self.assertEqual(state["current_plan"]["total_seconds"], 16)

        # 登记第 1 步（第 1 条 @6）
        r = self.record_api(job_id, {"op_no": 1, "start": 1, "end": 1, "seconds": 6})
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(body["outcome"], "recorded")
        self.assertEqual(body["job_status"], "active")
        # 重排：剩余第 3 条 @6，新操作号续编为 3
        plan = body["replan"]
        self.assertEqual(plan["steps_count"], 1)
        self.assertEqual([(s["op_no"], s["start"], s["end"], s["seconds"])
                          for s in plan["steps"]], [(3, 3, 3, 6)])
        self.assertEqual(plan["total_seconds"], 8)

        # 再登记最初计划里的操作号 2（第 3 条 @6）-> 恰好补足
        r = self.record_api(job_id, {"op_no": 2, "start": 3, "end": 3, "seconds": 6})
        self.assertEqual(r.get_json()["job_status"], "completed")
        state = self.state_api(job_id)
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["actual_totals"], [6, 0, 6])
        self.assertEqual(len(state["plan_versions"]), 2)

    def test_follow_replanned_ops_to_completion(self):
        job_id, _ = self.create_job_api([6, 0, 6])
        self.record_api(job_id, {"op_no": 1, "start": 1, "end": 1, "seconds": 6})
        state = self.state_api(job_id)
        next_op = state["current_plan"]["steps"][0]["op_no"]
        self.assertEqual(next_op, 3)
        r = self.record_api(job_id, {"op_no": next_op, "start": 3, "end": 3, "seconds": 6})
        self.assertEqual(r.get_json()["job_status"], "completed")

    def test_replan_adapts_to_different_coverage(self):
        # 初始最优 [3,2,3]：#1 第1条@1、#2 第1-3条@2、#3 第3条@1
        job_id, state = self.create_job_api([3, 2, 3])
        ops = [(s["op_no"], s["start_strip"], s["end_strip"], s["seconds"])
               for s in state["current_plan"]["steps"]]
        self.assertEqual(ops, [(1, 1, 1, 1), (2, 1, 3, 2), (3, 3, 3, 1)])

        # 现场实际把 #2 照成了第 1–2 条 @2（漏了第 3 条的 2 秒）
        r = self.record_api(job_id, {"op_no": 2, "start": 1, "end": 2, "seconds": 2})
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(body["job_status"], "active")
        # 实曝 [2,2,0]，剩余 [1,0,3] -> 第1条@1（#4）+ 第3条@3（#5），总 3+5=8
        replan = body["replan"]
        self.assertEqual(
            [(s["op_no"], s["start"], s["end"], s["seconds"]) for s in replan["steps"]],
            [(4, 1, 1, 1), (5, 3, 3, 3)],
        )
        self.assertEqual(replan["total_seconds"], 8)

        # 页面台账标注该记录与计划有出入
        state = self.state_api(job_id)
        rec2 = next(r for r in state["records"] if r["op_no"] == 2)
        self.assertEqual(rec2["matches_plan"], False)

        # 按重排步骤收尾，恰好补足、不超量
        self.record_api(job_id, {"op_no": 4, "start": 1, "end": 1, "seconds": 1})
        r = self.record_api(job_id, {"op_no": 5, "start": 3, "end": 3, "seconds": 3})
        self.assertEqual(r.get_json()["job_status"], "completed")
        self.assertEqual(self.state_api(job_id)["actual_totals"], [3, 2, 3])


class MisExposureTests(FlowTestBase):
    def test_overexposure_keeps_records_and_stops(self):
        job_id, _ = self.create_job_api([2, 2, 2])
        # 误曝：操作号 1 实际照 3 秒（目标 2）-> 三条都超 1 秒
        resp = self.record_api(job_id, {"op_no": 1, "start": 1, "end": 3, "seconds": 3})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        body = resp.get_json()
        self.assertEqual(body["outcome"], "recorded")
        self.assertEqual(body["job_status"], "spoiled")
        self.assertEqual(len(body["overexposed"]), 3)
        self.assertTrue(all(x["over"] == 1 for x in body["overexposed"]))
        self.assertIn("更换相纸", body["message"])

        state = self.state_api(job_id)
        self.assertEqual(state["status"], "spoiled")
        self.assertEqual(state["status_label"], "已超量 · 请换纸")
        self.assertEqual(state["actual_totals"], [3, 3, 3])
        self.assertEqual(state["record_count"], 1)
        self.assertEqual(state["records"][0]["seconds"], 3)
        # 没有因超量再生成排程版本（仍只有初始 v1）
        self.assertEqual([v["version_no"] for v in state["plan_versions"]], [1])

        # 页面显示红色换纸提示与保留的台账
        page = self.client.get(f"/jobs/{job_id}")
        text = page.get_data(as_text=True)
        self.assertIn("请更换相纸", text)
        self.assertIn("已停止续排", text)
        self.assertIn("第 1–3 条", text)  # 台账区间

        # 超量后继续登记另一条实曝：记录保留、仍不排程
        r2 = self.record_api(job_id, {"op_no": 2, "start": 1, "end": 1, "seconds": 1})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["job_status"], "spoiled")
        state = self.state_api(job_id)
        self.assertEqual(state["record_count"], 2)
        self.assertEqual([v["version_no"] for v in state["plan_versions"]], [1])

        # 触发超量的那条重复提交仍幂等
        dup = self.record_api(job_id, {"op_no": 1, "start": 1, "end": 3, "seconds": 3})
        self.assertEqual(dup.get_json()["outcome"], "duplicate")
        self.assertEqual(self.state_api(job_id)["record_count"], 2)

        # SQLite 最终核对：状态、明细、记录都在
        job_rows = self.db_rows("SELECT status, spoil_detail FROM jobs WHERE id=?", (job_id,))
        self.assertEqual(job_rows[0]["status"], "spoiled")
        self.assertIn("超 1 秒", job_rows[0]["spoil_detail"])
        recs = self.db_rows("SELECT op_no, seconds FROM actual_records WHERE job_id=? ORDER BY op_no", (job_id,))
        self.assertEqual([(r["op_no"], r["seconds"]) for r in recs], [(1, 3), (2, 1)])

        # 首页列表展示该任务的超量状态
        home = self.client.get("/").get_data(as_text=True)
        self.assertIn("已超量 · 请换纸", home)

    def test_misrecord_via_html_shows_prompt(self):
        job_id, _ = self.create_job_api([1, 1, 1])
        # 初始只有 #1 第1-3条 @1（总用时3）。通过表单误填 2 秒
        resp = self.client.post(
            f"/jobs/{job_id}/records",
            data={"op_no": "1", "start": "1", "end": "3", "seconds": "2"},
            follow_redirects=True,
        )
        text = resp.get_data(as_text=True)
        self.assertIn("超量", text)
        self.assertIn("更换相纸", text)
        state = self.state_api(job_id)
        self.assertEqual(state["status"], "spoiled")
        self.assertEqual(state["records"][0]["seconds"], 2)


class ApiListTests(FlowTestBase):
    def test_list_jobs(self):
        self.create_job_api([1, 2])
        self.create_job_api([0, 0, 0])
        resp = self.client.get("/api/jobs")
        jobs = resp.get_json()["jobs"]
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0]["targets"], [0, 0, 0])  # 最新在前
        self.assertEqual(jobs[1]["targets"], [1, 2])


if __name__ == "__main__":
    unittest.main(verbosity=2)
