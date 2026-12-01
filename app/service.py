"""暗房补光任务的业务逻辑：建任务、排程落库、实曝登记与按实曝重排。

状态机
------
job.status:
* ``active``    —— 仍有剩余补光需要（或刚建任务、已有排程）；
* ``completed`` —— 各条带累计实曝恰好等于目标；
* ``spoiled``   —— 有条带累计实曝超过目标：记录保留、停止续排、提示换纸。

实曝登记规则（对应需求原文）
----------------------------
* 按操作号登记 ``(条带区间, 整秒数)``；
* 同一任务内同一操作号：
  - 内容完全相同 -> 幂等，只记一次（返回 ``duplicate``）；
  - 内容不同     -> 退回（返回 ``conflict``，不覆盖、不新增）；
* 每次成功登记后按全部实曝重算：超量 -> ``spoiled`` 且不再排程；
  恰好补足 -> ``completed``；否则对剩余量生成新版本排程，操作号全局续编。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, Optional, Sequence

from .planner import (
    MOVE_SECONDS,
    PlannerError,
    actual_totals,
    content_key,
    optimize,
    remaining,
    validate_record_content,
)

STATUS_LABELS = {
    "active": "进行中",
    "completed": "已补足",
    "spoiled": "已超量 · 请换纸",
}


class JobNotFound(LookupError):
    pass


def _row_to_dict(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    return dict(row) if row is not None else None


def create_job(
    db: sqlite3.Connection,
    targets: Sequence[Any],
    paper_size: Optional[str] = None,
) -> int:
    """保存目标并生成初始最优排程，返回 job_id。"""
    from .planner import normalize_targets
    from .tanks import normalize_paper_size

    normalized = normalize_targets(targets)
    size = normalize_paper_size(paper_size)
    db.execute("BEGIN IMMEDIATE")
    try:
        cur = db.execute(
            "INSERT INTO jobs (paper_size, strip_count, status) VALUES (?, ?, 'active')",
            (size, len(normalized)),
        )
        job_id = int(cur.lastrowid)
        for idx, seconds in enumerate(normalized, start=1):
            db.execute(
                "INSERT INTO targets (job_id, strip_index, target_seconds) VALUES (?, ?, ?)",
                (job_id, idx, seconds),
            )
        _insert_plan_version(db, job_id, normalized, "初始排程")
        if all(t == 0 for t in normalized):
            db.execute(
                "UPDATE jobs SET status = 'completed', "
                "finished_at = datetime('now', 'localtime') WHERE id = ?",
                (job_id,),
            )
        db.commit()
        return job_id
    except Exception:
        db.rollback()
        raise


def _next_op_base(db: sqlite3.Connection, job_id: int) -> int:
    """新排程步骤的起始操作号：取该任务已有排程步骤与实曝记录的最大号 + 1。"""
    row = db.execute(
        """
        SELECT COALESCE(MAX(op_no), 0) AS m FROM (
            SELECT op_no FROM plan_steps WHERE job_id = ?
            UNION ALL
            SELECT op_no FROM actual_records WHERE job_id = ?
        )
        """,
        (job_id, job_id),
    ).fetchone()
    return int(row["m"]) + 1


def _insert_plan_version(
    db: sqlite3.Connection,
    job_id: int,
    residual: Sequence[int],
    reason: str,
) -> Dict[str, Any]:
    """对给定剩余量计算最优排程并写入一个新版本，返回版本摘要。调用方负责事务。"""
    plan = optimize(residual)
    version_no = int(
        db.execute(
            "SELECT COALESCE(MAX(version_no), 0) + 1 AS v FROM plan_versions WHERE job_id = ?",
            (job_id,),
        ).fetchone()["v"]
    )
    cur = db.execute(
        "INSERT INTO plan_versions (job_id, version_no, reason) VALUES (?, ?, ?)",
        (job_id, version_no, reason),
    )
    version_id = int(cur.lastrowid)
    base_op = _next_op_base(db, job_id)

    steps_out: List[Dict[str, Any]] = []
    for ordinal, step in enumerate(plan["steps"], start=1):
        op_no = base_op + ordinal - 1
        db.execute(
            """
            INSERT INTO plan_steps
                (plan_version_id, job_id, op_no, ordinal, start_strip, end_strip,
                 seconds, move_seconds, step_total)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                version_id,
                job_id,
                op_no,
                ordinal,
                step["start"],
                step["end"],
                step["seconds"],
                step["move_seconds"],
                step["step_total"],
            ),
        )
        steps_out.append({**step, "op_no": op_no, "ordinal": ordinal})

    return {
        "version_id": version_id,
        "version_no": version_no,
        "reason": reason,
        "created_at": None,
        "steps": steps_out,
        "light_total": plan["light_total"],
        "move_total": plan["move_total"],
        "steps_count": plan["steps_count"],
        "total_seconds": plan["total_seconds"],
        "optimal": plan["optimal"],
    }


def list_jobs(db: sqlite3.Connection) -> List[Dict[str, Any]]:
    rows = db.execute(
        """
        SELECT j.*,
               (SELECT GROUP_CONCAT(target_seconds, ',') FROM targets t
                 WHERE t.job_id = j.id ORDER BY t.strip_index) AS target_csv,
               (SELECT COUNT(*) FROM actual_records r WHERE r.job_id = j.id) AS record_count,
               (SELECT COALESCE(MAX(version_no), 0) FROM plan_versions v WHERE v.job_id = j.id)
                 AS plan_versions
        FROM jobs j ORDER BY j.id DESC
        """
    ).fetchall()
    jobs = []
    for row in rows:
        item = dict(row)
        item["status_label"] = STATUS_LABELS.get(item["status"], item["status"])
        item["targets"] = [int(x) for x in (item.get("target_csv") or "").split(",") if x != ""]
        jobs.append(item)
    return jobs


def get_job_row(db: sqlite3.Connection, job_id: int) -> sqlite3.Row:
    job = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        raise JobNotFound(f"任务 #{job_id} 不存在")
    return job


def _targets(db: sqlite3.Connection, job_id: int) -> List[int]:
    rows = db.execute(
        "SELECT target_seconds FROM targets WHERE job_id = ? ORDER BY strip_index",
        (job_id,),
    ).fetchall()
    return [int(r["target_seconds"]) for r in rows]


def _records(db: sqlite3.Connection, job_id: int) -> List[sqlite3.Row]:
    return db.execute(
        "SELECT * FROM actual_records WHERE job_id = ? ORDER BY op_no, id",
        (job_id,),
    ).fetchall()


def _plan_versions(db: sqlite3.Connection, job_id: int) -> List[Dict[str, Any]]:
    versions = db.execute(
        "SELECT * FROM plan_versions WHERE job_id = ? ORDER BY version_no",
        (job_id,),
    ).fetchall()
    result: List[Dict[str, Any]] = []
    for v in versions:
        step_rows = db.execute(
            "SELECT * FROM plan_steps WHERE plan_version_id = ? ORDER BY ordinal",
            (v["id"],),
        ).fetchall()
        steps = []
        light_total = move_total = total = 0
        for s in step_rows:
            d = dict(s)
            d["range_label"] = _range_label(s["start_strip"], s["end_strip"])
            # 与 planner / preview / replan 返回的步骤形状保持一致的别名
            d["start"] = int(s["start_strip"])
            d["end"] = int(s["end_strip"])
            d["length"] = int(s["end_strip"]) - int(s["start_strip"]) + 1
            d["light_seconds"] = int(s["seconds"])
            steps.append(d)
            light_total += int(s["seconds"])
            move_total += int(s["move_seconds"])
            total += int(s["step_total"])
        result.append(
            {
                "id": v["id"],
                "version_no": v["version_no"],
                "reason": v["reason"],
                "created_at": v["created_at"],
                "steps": steps,
                "light_total": light_total,
                "move_total": move_total,
                "steps_count": len(steps),
                "total_seconds": total,
            }
        )
    return result


def _range_label(start: int, end: int) -> str:
    if start == end:
        return f"第 {start} 条"
    return f"第 {start}–{end} 条（{end - start + 1} 条连露）"


def get_state(db: sqlite3.Connection, job_id: int) -> Dict[str, Any]:
    """组装任务详情页 / JSON API 所需的完整状态。"""
    job = get_job_row(db, job_id)
    targets = _targets(db, job_id)
    n = len(targets)
    rec_rows = _records(db, job_id)
    actual = actual_totals(
        [(r["start_strip"], r["end_strip"], r["seconds"]) for r in rec_rows], n
    )
    versions = _plan_versions(db, job_id)

    # 操作号 -> 计划内容（用于在实曝记录上标注是否与计划一致）
    planned_by_op: Dict[int, Dict[str, Any]] = {}
    for v in versions:
        for s in v["steps"]:
            planned_by_op[s["op_no"]] = s

    records = []
    recorded_ops = set()
    for r in rec_rows:
        recorded_ops.add(int(r["op_no"]))
        planned = planned_by_op.get(int(r["op_no"]))
        matches_plan = None
        if planned is not None:
            matches_plan = (
                int(planned["start_strip"]) == int(r["start_strip"])
                and int(planned["end_strip"]) == int(r["end_strip"])
                and int(planned["seconds"]) == int(r["seconds"])
            )
        records.append(
            {
                "id": r["id"],
                "op_no": r["op_no"],
                "start_strip": r["start_strip"],
                "end_strip": r["end_strip"],
                "seconds": r["seconds"],
                "content_key": r["content_key"],
                "created_at": r["created_at"],
                "range_label": _range_label(r["start_strip"], r["end_strip"]),
                "planned": (
                    {
                        "op_no": planned["op_no"],
                        "start_strip": planned["start_strip"],
                        "end_strip": planned["end_strip"],
                        "seconds": planned["seconds"],
                        "version_no": next(
                            v["version_no"] for v in versions if v["id"] == planned["plan_version_id"]
                        ),
                    }
                    if planned is not None
                    else None
                ),
                "matches_plan": matches_plan,
            }
        )

    strips = []
    for i, target in enumerate(targets):
        if actual[i] > target:
            state = "over"
        elif actual[i] == target:
            state = "done"
        else:
            state = "pending"
        strips.append(
            {
                "strip": i + 1,
                "target": target,
                "actual": actual[i],
                "remaining": target - actual[i],
                "over": max(0, actual[i] - target),
                "state": state,
            }
        )

    current_plan = versions[-1] if versions else None
    # 登记表单的操作号候选：所有版本中的计划步骤（标注是否已登记）
    op_options = []
    for v in versions:
        for s in v["steps"]:
            op_options.append(
                {
                    "op_no": s["op_no"],
                    "version_no": v["version_no"],
                    "range_label": s["range_label"],
                    "seconds": s["seconds"],
                    "recorded": s["op_no"] in recorded_ops,
                }
            )

    overexposed = [s for s in strips if s["state"] == "over"]
    return {
        "job": dict(job),
        "status": job["status"],
        "status_label": STATUS_LABELS.get(job["status"], job["status"]),
        "strip_count": n,
        "targets": targets,
        "actual_totals": actual,
        "strips": strips,
        "records": records,
        "plan_versions": versions,
        "current_plan": current_plan,
        "op_options": op_options,
        "overexposed": overexposed,
        "record_count": len(records),
        "move_seconds_per_step": MOVE_SECONDS,
    }


def register_actual(db: sqlite3.Connection, job_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
    """登记一条实曝记录并触发重排/状态流转。返回结构化结果。

    outcome 取值：
      recorded   —— 新记录已写入，并重排/流转（job_status 为
                    active/completed/spoiled；spoiled 时不再生成排程）；
      duplicate  —— 同号同内容，幂等忽略；
      conflict   —— 同号不同内容，退回（未写入）。
    校验失败抛 ``PlannerError``；任务不存在抛 ``JobNotFound``。

    超量后仍允许追加实曝日志（记录一律保留），但超量分支不会再写排程版本，
    即“停止续排、提示换纸”。
    """
    job = get_job_row(db, job_id)
    targets = _targets(db, job_id)
    n = len(targets)

    op, start, end, seconds = validate_record_content(
        n,
        payload.get("op_no"),
        payload.get("start"),
        payload.get("end"),
        payload.get("seconds"),
        payload.get("strips"),
    )
    key = content_key(op, start, end, seconds)

    db.execute("BEGIN IMMEDIATE")
    try:
        existing = db.execute(
            "SELECT * FROM actual_records WHERE job_id = ? AND op_no = ?",
            (job_id, op),
        ).fetchone()

        if existing is not None:
            same_content = (
                int(existing["start_strip"]) == start
                and int(existing["end_strip"]) == end
                and int(existing["seconds"]) == seconds
            )
            if same_content:
                db.commit()
                state = get_state(db, job_id)
                return {
                    "outcome": "duplicate",
                    "message": (
                        f"操作号 #{op} 的内容（{_range_label(start, end)}、"
                        f"{seconds} 整秒）此前已登记，同号同内容只记一次，未重复写入。"
                    ),
                    "record": dict(existing),
                    "state": state,
                }
            db.rollback()
            existing_d = dict(existing)
            return {
                "outcome": "conflict",
                "message": (
                    f"登记退回：操作号 #{op} 已存在不同内容的实曝记录"
                    f"（{_range_label(existing['start_strip'], existing['end_strip'])}、"
                    f"{existing['seconds']} 秒），与本次提交"
                    f"（{_range_label(start, end)}、{seconds} 秒）有出入；"
                    "同号只能登记一次实际结果，请核对现场记录。"
                ),
                "existing": {
                    "op_no": op,
                    "start_strip": existing_d["start_strip"],
                    "end_strip": existing_d["end_strip"],
                    "seconds": existing_d["seconds"],
                },
                "submitted": {
                    "op_no": op,
                    "start_strip": start,
                    "end_strip": end,
                    "seconds": seconds,
                },
            }

        # 任务即使已处于 spoiled，也允许继续登记实曝日志（记录一律保留）；
        # 超量分支不会再生成任何排程，即“停止续排、提示换纸”。
        db.execute(
            """
            INSERT INTO actual_records
                (job_id, op_no, start_strip, end_strip, seconds, content_key)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (job_id, op, start, end, seconds, key),
        )

        rec_rows = _records(db, job_id)
        actual = actual_totals(
            [(r["start_strip"], r["end_strip"], r["seconds"]) for r in rec_rows], n
        )
        overexposed = [
            {
                "strip": i + 1,
                "target": targets[i],
                "actual": actual[i],
                "over": actual[i] - targets[i],
            }
            for i in range(n)
            if actual[i] > targets[i]
        ]

        if overexposed:
            detail = "；".join(
                f"第 {x['strip']} 条累计实曝 {x['actual']} 秒，超过目标 {x['target']} 秒"
                f"（超 {x['over']} 秒）"
                for x in overexposed
            )
            db.execute(
                "UPDATE jobs SET status = 'spoiled', spoil_detail = ?, "
                "finished_at = COALESCE(finished_at, datetime('now', 'localtime')) WHERE id = ?",
                (detail, job_id),
            )
            db.commit()
            state = get_state(db, job_id)
            return {
                "outcome": "recorded",
                "job_status": "spoiled",
                "overexposed": overexposed,
                "message": f"检测到超量：{detail}。实曝记录已保留，已停止续排，请更换相纸。",
                "record": {
                    "op_no": op,
                    "start_strip": start,
                    "end_strip": end,
                    "seconds": seconds,
                },
                "state": state,
            }

        resid = remaining(targets, actual)
        if all(x == 0 for x in resid):
            db.execute(
                "UPDATE jobs SET status = 'completed', "
                "finished_at = datetime('now', 'localtime') WHERE id = ?",
                (job_id,),
            )
            db.commit()
            state = get_state(db, job_id)
            return {
                "outcome": "recorded",
                "job_status": "completed",
                "message": "实曝与目标恰好一致，各条带均已补足，任务完成。",
                "record": {
                    "op_no": op,
                    "start_strip": start,
                    "end_strip": end,
                    "seconds": seconds,
                },
                "state": state,
            }

        new_version = _insert_plan_version(db, job_id, resid, f"按操作号 #{op} 实曝后重排")
        db.execute("UPDATE jobs SET status = 'active' WHERE id = ?", (job_id,))
        db.commit()
        state = get_state(db, job_id)
        return {
            "outcome": "recorded",
            "job_status": "active",
            "replan": new_version,
            "message": (
                f"操作号 #{op} 实曝已登记；已按最新实曝重排，"
                f"剩余 {new_version['steps_count']} 步、最短总用时 "
                f"{new_version['total_seconds']} 秒。"
            ),
            "record": {
                "op_no": op,
                "start_strip": start,
                "end_strip": end,
                "seconds": seconds,
            },
            "state": state,
        }
    except Exception:
        # 仅在事务仍打开时回滚；commit 之后的异常不应误回滚已提交数据
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def targets_to_json(targets: Sequence[int]) -> str:
    return json.dumps(list(targets), ensure_ascii=False)
