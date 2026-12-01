"""药液槽（显影槽）台账业务逻辑：建槽、整批下槽确认、槽账查询。

业务规则（对应需求）
--------------------
* 每槽登记**一种相纸尺寸**的新配药液，以及它能处理的**同尺寸相纸张数**
  （容量 ``capacity``）。
* 工位在槽账页勾选相纸，**整批确认下槽**。确认以事务生效瞬间的状态为准：
  - 每张相纸都必须已补足（``jobs.status = 'completed'``）且从未下槽
    （``tank_entries`` 中无记录）；
  - 相纸尺寸必须与槽一致；
  - 整批张数必须在该槽当前余量内。
  任一条件不符 -> **整批退回**，槽账与余量保持不变，并逐张说明原因。
* 原单重发：以 ``client_key`` 作为幂等键，重发返回原批次，药液只扣一次。
* 已下槽的相纸若因补记实曝变为超量（``spoiled``），槽账中**标出该纸供工位挑出**；
  已耗药液照计（余量不因挑出而回补）。
* 全部数据落 SQLite，重启后仍可按槽查批次与余量。
"""

from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional, Sequence

import sqlite3

# 支持登记的相纸尺寸（英寸）；新增尺寸只需扩展此表
PAPER_SIZES: List[str] = ["4×5", "5×7", "8×10", "11×14", "16×20"]
DEFAULT_PAPER_SIZE: str = "8×10"
MAX_CAPACITY = 100000

JOB_STATUS_LABELS = {
    "active": "进行中",
    "completed": "已补足",
    "spoiled": "已超量 · 请换纸",
}


class TankError(ValueError):
    """槽账相关错误。``status`` 为建议的 HTTP 状态码。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class TankNotFound(LookupError):
    pass


# ---------------------------------------------------------------------------
# 输入规范化
# ---------------------------------------------------------------------------

def normalize_paper_size(value: Optional[str]) -> str:
    """校验相纸尺寸；空值回落到默认尺寸。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return DEFAULT_PAPER_SIZE
    if not isinstance(value, str):
        raise TankError(f"相纸尺寸必须是字符串，收到：{value!r}")
    size = value.strip()
    if size not in PAPER_SIZES:
        raise TankError(f"不支持的相纸尺寸：{size}；可选：{ '、'.join(PAPER_SIZES) }")
    return size


def _parse_capacity(value: Any) -> int:
    if isinstance(value, bool):
        raise TankError("容量必须是正整数")
    try:
        if isinstance(value, str):
            text = value.strip()
            if not text or not text.lstrip("+").isdigit():
                raise TankError(f"容量必须是正整数，收到：{value!r}")
            capacity = int(text)
        else:
            capacity = int(value)
    except (TypeError, ValueError) as exc:
        raise TankError("容量必须是正整数") from exc
    if not (1 <= capacity <= MAX_CAPACITY):
        raise TankError(f"容量必须在 1~{MAX_CAPACITY} 张之间")
    return capacity


def _parse_job_ids(payload: Dict[str, Any]) -> List[int]:
    """从 API/表单载荷中解析去重后的相纸任务 id 列表（保持提交顺序）。"""
    raw = payload.get("job_ids")
    if raw is None:
        raw = payload.get("jobs")
    if raw is None:
        raw = []
    if isinstance(raw, (str, int)):
        raw = [raw]
    if not isinstance(raw, Sequence):
        raise TankError("job_ids 必须是相纸任务号数组")

    ids: List[int] = []
    seen = set()
    duplicates: List[int] = []
    for item in raw:
        if isinstance(item, bool):
            raise TankError("相纸任务号必须是正整数")
        try:
            if isinstance(item, str):
                text = item.strip()
                if not text or not text.lstrip("+").isdigit():
                    raise TankError(f"相纸任务号必须是正整数，收到：{item!r}")
                job_id = int(text)
            else:
                job_id = int(item)
        except (TypeError, ValueError) as exc:
            raise TankError("相纸任务号必须是正整数") from exc
        if job_id < 1:
            raise TankError("相纸任务号必须是正整数")
        if job_id in seen:
            duplicates.append(job_id)
            continue
        seen.add(job_id)
        ids.append(job_id)
    if duplicates:
        raise TankError(f"相纸 { '、'.join(f'#{x}' for x in duplicates) } 在本批中被重复勾选，请每张只选一次")
    if not ids:
        raise TankError("请至少勾选 1 张相纸再确认下槽")
    return ids


# ---------------------------------------------------------------------------
# 建槽
# ---------------------------------------------------------------------------

def create_tank(db: sqlite3.Connection, paper_size: Any, capacity: Any) -> int:
    """登记一槽新配药液，返回 tank_id。"""
    size = normalize_paper_size(paper_size)
    cap = _parse_capacity(capacity)

    db.execute("BEGIN IMMEDIATE")
    try:
        cur = db.execute(
            "INSERT INTO tanks (paper_size, capacity) VALUES (?, ?)",
            (size, cap),
        )
        tank_id = int(cur.lastrowid)
        db.commit()
        return tank_id
    except Exception:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def get_tank_row(db: sqlite3.Connection, tank_id: int) -> sqlite3.Row:
    row = db.execute("SELECT * FROM tanks WHERE id = ?", (tank_id,)).fetchone()
    if row is None:
        raise TankNotFound(f"药液槽 #{tank_id} 不存在")
    return row


def list_tanks(db: sqlite3.Connection) -> List[Dict[str, Any]]:
    """所有药液槽及其实时余量（已耗药液按 tank_entries 实际行数计）。"""
    rows = db.execute(
        """
        SELECT t.*,
               (SELECT COUNT(*) FROM tank_entries e WHERE e.tank_id = t.id) AS used,
               (SELECT COUNT(*) FROM tank_batches b WHERE b.tank_id = t.id) AS batch_count,
               (SELECT COUNT(*) FROM tank_entries e2
                 JOIN jobs j ON j.id = e2.job_id
                 WHERE e2.tank_id = t.id AND j.status = 'spoiled') AS spoiled_count
        FROM tanks t ORDER BY t.id DESC
        """
    ).fetchall()
    tanks = []
    for row in rows:
        item = dict(row)
        item["remaining"] = int(row["capacity"]) - int(row["used"])
        item["exhausted"] = item["remaining"] <= 0
        tanks.append(item)
    return tanks


def _entries_for_batch(db: sqlite3.Connection, batch_id: int) -> List[Dict[str, Any]]:
    rows = db.execute(
        """
        SELECT e.*, j.status AS job_status, j.strip_count, j.spoil_detail
        FROM tank_entries e
        JOIN jobs j ON j.id = e.job_id
        WHERE e.batch_id = ?
        ORDER BY e.id
        """,
        (batch_id,),
    ).fetchall()
    entries = []
    for r in rows:
        entries.append(
            {
                "entry_id": r["id"],
                "job_id": r["job_id"],
                "paper_size": r["paper_size"],
                "strip_count": r["strip_count"],
                "job_status": r["job_status"],
                "status_label": JOB_STATUS_LABELS.get(r["job_status"], r["job_status"]),
                "spoiled": r["job_status"] == "spoiled",
                "spoil_detail": r["spoil_detail"],
                "created_at": r["created_at"],
            }
        )
    return entries


def get_tank_state(db: sqlite3.Connection, tank_id: int) -> Dict[str, Any]:
    """组装槽账页 / JSON API 所需的完整状态。"""
    tank = get_tank_row(db, tank_id)
    used = int(
        db.execute(
            "SELECT COUNT(*) AS c FROM tank_entries WHERE tank_id = ?", (tank_id,)
        ).fetchone()["c"]
    )
    remaining = int(tank["capacity"]) - used

    batch_rows = db.execute(
        "SELECT * FROM tank_batches WHERE tank_id = ? ORDER BY id",
        (tank_id,),
    ).fetchall()
    batches = []
    spoiled_dipped: List[Dict[str, Any]] = []
    for b in batch_rows:
        entries = _entries_for_batch(db, b["id"])
        batch = {
            "id": b["id"],
            "client_key": b["client_key"],
            "sheet_count": b["sheet_count"],
            "note": b["note"],
            "created_at": b["created_at"],
            "entries": entries,
        }
        batches.append(batch)
        for e in entries:
            if e["spoiled"]:
                spoiled_dipped.append(
                    {
                        "job_id": e["job_id"],
                        "batch_id": b["id"],
                        "paper_size": e["paper_size"],
                        "spoil_detail": e["spoil_detail"],
                    }
                )

    # 同尺寸相纸候选：标注当前是否可下槽及不可下槽的原因
    dipped_rows = db.execute(
        "SELECT job_id FROM tank_entries WHERE tank_id = ?", (tank_id,)
    ).fetchall()
    dipped_ids = {int(r["job_id"]) for r in dipped_rows}

    job_rows = db.execute(
        "SELECT * FROM jobs WHERE paper_size = ? ORDER BY id",
        (tank["paper_size"],),
    ).fetchall()
    candidates = []
    for j in job_rows:
        reasons: List[str] = []
        job_id = int(j["id"])
        if job_id in dipped_ids:
            reasons.append("已下槽，不可重复下槽")
        if j["status"] == "spoiled":
            reasons.append("已超量，请换纸")
        elif j["status"] == "active":
            reasons.append("尚未补足（仍有补光缺口）")
        eligible = not reasons
        candidates.append(
            {
                "job_id": job_id,
                "created_at": j["created_at"],
                "paper_size": j["paper_size"],
                "strip_count": j["strip_count"],
                "status": j["status"],
                "status_label": JOB_STATUS_LABELS.get(j["status"], j["status"]),
                "dipped": job_id in dipped_ids,
                "eligible": eligible,
                "reject_reasons": reasons,
            }
        )

    eligible_count = sum(1 for c in candidates if c["eligible"])
    return {
        "tank": dict(tank),
        "tank_id": tank_id,
        "paper_size": tank["paper_size"],
        "capacity": int(tank["capacity"]),
        "used": used,
        "remaining": remaining,
        "exhausted": remaining <= 0,
        "batches": batches,
        "batch_count": len(batches),
        "candidates": candidates,
        "eligible_count": eligible_count,
        "spoiled_dipped": spoiled_dipped,
        "paper_sizes": PAPER_SIZES,
    }


def get_job_tank_info(db: sqlite3.Connection, job_id: int) -> Optional[Dict[str, Any]]:
    """相纸任务的下槽信息（未下槽返回 None），供任务页展示。"""
    row = db.execute(
        """
        SELECT e.id AS entry_id, e.tank_id, e.batch_id, e.created_at,
               t.paper_size, b.client_key
        FROM tank_entries e
        JOIN tanks t ON t.id = e.tank_id
        JOIN tank_batches b ON b.id = e.batch_id
        WHERE e.job_id = ?
        """,
        (job_id,),
    ).fetchone()
    if row is None:
        return None
    return dict(row)


# ---------------------------------------------------------------------------
# 整批下槽确认
# ---------------------------------------------------------------------------

def confirm_batch(db: sqlite3.Connection, tank_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
    """整批确认下槽；条件不符整批退回（不写任何数据）。

    返回结构：
      * 成功 ``{"outcome": "confirmed", "batch": ..., "state": ...}``；
      * 原单重发 ``{"outcome": "duplicate_batch", "batch": ..., "state": ...}``；
      * 条件不符抛 :class:`TankError`（HTTP 409），消息逐张列明原因。
    """
    job_ids = _parse_job_ids(payload)

    raw_key = payload.get("client_key")
    client_key = str(raw_key).strip() if raw_key is not None and str(raw_key).strip() else uuid.uuid4().hex
    note = payload.get("note")
    memo = str(note).strip()[:200] if note is not None and str(note).strip() else None

    # 先取写锁再读槽与余量，保证“以确认生效时的情况为准”的并发一致性
    db.execute("BEGIN IMMEDIATE")
    try:
        tank = db.execute("SELECT * FROM tanks WHERE id = ?", (tank_id,)).fetchone()
        if tank is None:
            db.rollback()
            raise TankNotFound(f"药液槽 #{tank_id} 不存在")

        # ---- 幂等：原单重发返回原批，只扣一次 ----
        existing = db.execute(
            "SELECT * FROM tank_batches WHERE client_key = ?", (client_key,)
        ).fetchone()
        if existing is not None:
            if int(existing["tank_id"]) != tank_id:
                db.rollback()
                raise TankError(
                    f"幂等单 {client_key} 已用于药液槽 #{existing['tank_id']}，不能改投到本槽",
                    status=409,
                )
            db.commit()
            state = get_tank_state(db, tank_id)
            batch = next(b for b in state["batches"] if b["id"] == existing["id"])
            return {
                "outcome": "duplicate_batch",
                "message": (
                    f"原单重发：该确认单（{client_key[:8]}…）此前已生效，"
                    f"返回原批次 #{existing['id']}（{existing['sheet_count']} 张），药液只扣一次。"
                ),
                "batch": batch,
                "state": state,
            }

        # ---- 以确认生效时的情况为准，逐张校验 ----
        problems: List[str] = []
        valid_jobs: List[sqlite3.Row] = []
        already_dipped = {
            int(r["job_id"])
            for r in db.execute(
                "SELECT job_id FROM tank_entries WHERE tank_id = ?", (tank_id,)
            ).fetchall()
        }
        used_now = len(already_dipped)
        remaining_now = int(tank["capacity"]) - used_now

        for job_id in job_ids:
            job = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if job is None:
                problems.append(f"相纸 #{job_id}：任务不存在")
                continue
            reasons: List[str] = []
            if job["paper_size"] != tank["paper_size"]:
                reasons.append(
                    f"尺寸 {job['paper_size']} 与本槽尺寸 {tank['paper_size']} 不一致"
                )
            if job_id in already_dipped:
                reasons.append("已下过槽，每张相纸只能下槽一次")
            if job["status"] == "spoiled":
                reasons.append("已超量，请换纸，不能下槽")
            elif job["status"] != "completed":
                reasons.append("尚未补足（仍有补光缺口），不能下槽")
            if reasons:
                problems.append(f"相纸 #{job_id}：" + "；".join(reasons))
                continue
            valid_jobs.append(job)

        if len(job_ids) > remaining_now:
            problems.append(
                f"本批共 {len(job_ids)} 张，超过该槽当前余量 {remaining_now} 张"
                f"（容量 {tank['capacity']} 张、已耗 {used_now} 张）"
            )

        if problems:
            db.rollback()
            raise TankError(
                "整批下槽退回，槽账与余量未变：" + "；".join(problems) + "。",
                status=409,
            )

        # ---- 全部通过：整批写入（批次 + 明细），原子提交 ----
        cur = db.execute(
            "INSERT INTO tank_batches (tank_id, client_key, sheet_count, note) VALUES (?, ?, ?, ?)",
            (tank_id, client_key, len(valid_jobs), memo),
        )
        batch_id = int(cur.lastrowid)
        for job in valid_jobs:
            db.execute(
                "INSERT INTO tank_entries (tank_id, batch_id, job_id, paper_size) VALUES (?, ?, ?, ?)",
                (tank_id, batch_id, job["id"], tank["paper_size"]),
            )
        db.commit()

        state = get_tank_state(db, tank_id)
        batch = next(b for b in state["batches"] if b["id"] == batch_id)
        return {
            "outcome": "confirmed",
            "message": (
                f"批次 #{batch_id} 已确认下槽：{len(valid_jobs)} 张 {tank['paper_size']} 相纸，"
                f"槽余量 {state['used']}/{state['capacity']} 已耗，剩余 {state['remaining']} 张。"
            ),
            "batch": batch,
            "client_key": client_key,
            "state": state,
        }
    except (TankError, TankNotFound):
        # 业务异常已在内部 rollback，直接上抛
        raise
    except Exception:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
