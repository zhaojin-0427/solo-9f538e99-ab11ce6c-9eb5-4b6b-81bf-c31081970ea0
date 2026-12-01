"""Web 页面路由与 JSON API。"""

from __future__ import annotations

from typing import Any, Dict, List

from flask import (
    Blueprint,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from .db import get_db
from .planner import PlannerError, normalize_targets, optimize
from .service import (
    JobNotFound,
    create_job,
    get_state,
    list_jobs,
    register_actual,
)

web_bp = Blueprint("web", __name__)
api_bp = Blueprint("api", __name__)


# ---------------------------------------------------------------------------
# 表单解析
# ---------------------------------------------------------------------------

def parse_targets_form(form) -> List[int]:
    """从新建任务表单解析目标秒数。

    页面上最多 6 个 ``name="targets"`` 输入框（带 id ``target-1..6``），
    另有 ``count`` 选择条带数（JS 会禁用多余行；无 JS 时服务端按 count 截断）。
    末尾空行视为未使用的录入行自动裁掉；中间空行报错。
    """
    count_raw = (form.get("count") or "").strip()
    count = int(count_raw) if count_raw.isdigit() else None
    if count is not None and not (1 <= count <= 6):
        raise PlannerError("条带数量必须在 1~6 之间")

    raw_list = form.getlist("targets")
    if not raw_list:
        raw_list = [form.get(f"target_{i}", "") for i in range(1, 7)]

    values: List[str | None] = []
    for raw in raw_list:
        text = (raw or "").strip()
        values.append(text if text != "" else None)

    while values and values[-1] is None:
        values.pop()

    if count is not None and len(values) > count:
        values = values[:count]
    if not values:
        raise PlannerError("请至少录入 1 条条带的补光秒数（整数 0~6）")
    if any(v is None for v in values):
        raise PlannerError("存在未填写补光秒数的条带；不需要补光的条带请填 0")

    return normalize_targets(values)


def _json_payload() -> Dict[str, Any]:
    data = request.get_json(silent=True)
    if data is None:
        data = request.form.to_dict(flat=True)
    if not isinstance(data, dict):
        raise PlannerError("请求体必须是 JSON 对象，例如 {\"targets\": [2, 2, 2]}")
    return data


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------

@web_bp.get("/")
def index():
    jobs = list_jobs(get_db())
    return render_template("index.html", jobs=jobs)


@web_bp.get("/jobs/new")
def new_job():
    return render_template("new.html", error=None)


@web_bp.post("/jobs")
def create_job_web():
    try:
        targets = parse_targets_form(request.form)
    except PlannerError as exc:
        return render_template("new.html", error=str(exc)), 400

    job_id = create_job(get_db(), targets)
    flash(
        f"已保存 {len(targets)} 条条带的目标补光秒数，并按“开灯秒数 + 每步移板 2 秒”"
        "排出用时最短的步骤。",
        "success",
    )
    return redirect(url_for("web.job_detail", job_id=job_id))


@web_bp.get("/jobs/<int:job_id>")
def job_detail(job_id: int):
    try:
        state = get_state(get_db(), job_id)
    except JobNotFound:
        abort(404)
    return render_template("job.html", s=state)


@web_bp.post("/jobs/<int:job_id>/records")
def add_record_web(job_id: int):
    try:
        result = register_actual(get_db(), job_id, request.form)
    except JobNotFound:
        abort(404)
    except PlannerError as exc:
        flash(f"登记退回：{exc}", "error")
        return redirect(url_for("web.job_detail", job_id=job_id))

    outcome = result["outcome"]
    if outcome == "recorded":
        flash(result["message"], "error" if result.get("job_status") == "spoiled" else "success")
    elif outcome == "duplicate":
        flash(result["message"], "info")
    elif outcome == "conflict":
        flash(result["message"], "error")
    elif outcome == "stopped":
        flash(result["message"], "error")
    return redirect(url_for("web.job_detail", job_id=job_id))


# ---------------------------------------------------------------------------
# JSON API（便于脚本化自测与外部集成）
# ---------------------------------------------------------------------------

@api_bp.get("/jobs")
def api_list_jobs():
    return jsonify({"ok": True, "jobs": list_jobs(get_db())})


@api_bp.post("/jobs")
def api_create_job():
    try:
        payload = _json_payload()
        targets = normalize_targets(payload.get("targets"))
    except PlannerError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    job_id = create_job(get_db(), targets)
    state = get_state(get_db(), job_id)
    return jsonify({"ok": True, "job_id": job_id, "state": state}), 201


@api_bp.get("/jobs/<int:job_id>")
def api_job_detail(job_id: int):
    try:
        state = get_state(get_db(), job_id)
    except JobNotFound:
        return jsonify({"ok": False, "error": f"任务 #{job_id} 不存在"}), 404
    return jsonify({"ok": True, "state": state})


@api_bp.post("/jobs/<int:job_id>/records")
def api_add_record(job_id: int):
    try:
        payload = _json_payload()
        result = register_actual(get_db(), job_id, payload)
    except JobNotFound:
        return jsonify({"ok": False, "error": f"任务 #{job_id} 不存在"}), 404
    except PlannerError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    if result["outcome"] == "conflict":
        return jsonify({"ok": False, **result}), 409
    if result["outcome"] == "stopped":
        return jsonify({"ok": False, **result}), 409
    return jsonify({"ok": True, **result}), 200


@api_bp.post("/plan/preview")
def api_plan_preview():
    try:
        payload = _json_payload()
        plan = optimize(payload.get("targets"))
    except PlannerError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    for index, step in enumerate(plan["steps"], start=1):
        step["op_no"] = index
    return jsonify({"ok": True, "plan": plan})


@api_bp.get("/plan/preview")
def api_plan_preview_get():
    raw = request.args.get("targets", "")
    try:
        plan = optimize(raw)  # normalize_targets 接受逗号/空格分隔字符串
    except PlannerError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    for index, step in enumerate(plan["steps"], start=1):
        step["op_no"] = index
    return jsonify({"ok": True, "plan": plan})
