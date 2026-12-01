"""暗房条带补光排程核心算法（纯 Python，无 Web 依赖）。

业务规则
--------
* 一张相纸上并排有 n 条条带（1 <= n <= 6），每条需要的补光秒数为
  整数 0..6（``targets[i]``，0 表示该条不需要补光）。
* 遮光板每次只能露出**连续的 1~3 条**，一次操作（一步）对该区间
  开灯照射 ``seconds`` 个整秒。
* 每一步都要算上：开灯时间 ``seconds`` + 移板耗时 ``MOVE_SECONDS``（2 秒）。
* 目标是找到总用时最短、且每条条带累计受光恰好等于目标秒数的步骤集合。

最优性说明
----------
同一个连续区间若拆成多步，合并成一步后开灯秒数不变、却少付一次
2 秒移板，因此最优解中每个合法区间至多出现一次、只带一个正整数权重。
下面的扫描 DP 按条带从左到右决策每个起点的三类区间（长度 1/2/3）
的权重，状态极小且给出精确最优解。
"""

from __future__ import annotations

from functools import lru_cache
from typing import Dict, List, Sequence, Tuple

MAX_STRIPS = 6
MIN_TARGET = 0
MAX_TARGET = 6
MAX_INTERVAL_LEN = 3
MOVE_SECONDS = 2

# 一步排程：(起始条带 0-based, 结束条带 0-based 含端点, 开灯整秒数)
Step = Tuple[int, int, int]
Plan = Dict[str, object]


class PlannerError(ValueError):
    """输入不满足排程约束。"""


def normalize_targets(values: Sequence[object]) -> List[int]:
    """把表单/API 传入的目标规范化为 1..6 个 0..6 的整数。"""
    if values is None:
        raise PlannerError("请录入至少 1 条、至多 6 条条带的补光秒数")
    if isinstance(values, str):
        # 允许 "2,2,2" / "2 2 2" / 中文逗号 形式
        cleaned = values.replace("，", ",").replace(" ", ",")
        values = [p for p in cleaned.split(",") if p != ""]
    targets: List[int] = []
    for raw in values:
        if isinstance(raw, bool):
            raise PlannerError("补光秒数必须是 0~6 的整数")
        try:
            if isinstance(raw, str):
                text = raw.strip()
                if not text or not text.lstrip("+").isdigit():
                    raise PlannerError(f"补光秒数必须是整数，收到：{raw!r}")
                value = int(text)
            else:
                value = int(raw)
        except (TypeError, ValueError) as exc:
            raise PlannerError(f"补光秒数必须是 0~6 的整数，收到：{raw!r}") from exc
        if not (MIN_TARGET <= value <= MAX_TARGET):
            raise PlannerError(f"每条条带的补光秒数必须在 0~6 之间，收到：{value}")
        targets.append(value)
    if not (1 <= len(targets) <= MAX_STRIPS):
        raise PlannerError("条带数量必须在 1~6 之间")
    return targets


def intervals(n: int) -> List[Tuple[int, int]]:
    """返回 n 条条带上所有合法连续区间（长度 1~3），按起点、终点排序。"""
    result: List[Tuple[int, int]] = []
    for left in range(n):
        for right in range(left, min(n, left + MAX_INTERVAL_LEN)):
            result.append((left, right))
    return result


def optimize(targets: Sequence[int]) -> Plan:
    """计算最短用时排程（精确最优，详见模块文档的扫描 DP 说明）。

    返回字典中每个 step 的条带编号为 1-based：
        {"start": 1, "end": 3, "length": 3, "seconds": 2,
         "light_seconds": 2, "move_seconds": 2, "step_total": 4}
    并附 light_total / move_total / steps_count / total_seconds。
    """
    targets = normalize_targets(targets)
    n = len(targets)
    infinity = 10**9

    @lru_cache(maxsize=None)
    def solve(i: int, p: int, q: int) -> int:
        """定稿第 i..n-1 条带所需的最小额外用时。

        p：此前开始的区间已给第 i 条的受光秒数；
        q：此前开始的区间已给第 i+1 条的受光秒数。
        """
        if i >= n:
            return 0 if p == 0 and q == 0 else infinity
        need = targets[i] - p
        if need < 0:
            return infinity  # 既往区间已让本条超量，该分支不可行
        best = infinity
        max_c = need if i + 2 < n else 0  # 三条区间 [i, i+2]
        for c in range(max_c + 1):
            b_upper = need - c if i + 1 < n else 0  # 双条区间 [i, i+1]
            for b in range(b_upper + 1):
                a = need - b - c  # 单条区间 [i, i] 权重
                if a < 0:
                    continue
                cost = 0
                if a > 0:
                    cost += a + MOVE_SECONDS
                if b > 0:
                    cost += b + MOVE_SECONDS
                if c > 0:
                    cost += c + MOVE_SECONDS
                # 下一定稿位置 i+1：其“当前已受光”= q+b+c；
                # 其“下一条已受光”只有本次的三条区间权重 c。
                candidate = cost + solve(i + 1, q + b + c, c)
                if candidate < best:
                    best = candidate
        return best

    best_total = solve(0, 0, 0)
    if best_total >= infinity:
        raise PlannerError("无法排出满足约束的步骤")

    # 回溯：按确定性顺序（c 升序、b 升序）取第一个达到最优代价的选择，
    # 保证同一输入永远得到同一排程（操作号稳定）。
    raw_steps: List[Step] = []
    i, p, q = 0, 0, 0
    while i < n:
        need = targets[i] - p
        if need < 0:
            raise PlannerError("排程回溯失败")
        chosen: Tuple[int, int, int] | None = None
        max_c = need if i + 2 < n else 0
        for c in range(max_c + 1):
            b_upper = need - c if i + 1 < n else 0
            for b in range(b_upper + 1):
                a = need - b - c
                if a < 0:
                    continue
                cost = 0
                if a > 0:
                    cost += a + MOVE_SECONDS
                if b > 0:
                    cost += b + MOVE_SECONDS
                if c > 0:
                    cost += c + MOVE_SECONDS
                candidate = cost + solve(i + 1, q + b + c, c)
                if candidate == solve(i, p, q):
                    chosen = (a, b, c)
                    break
            if chosen is not None:
                break
        if chosen is None:
            raise PlannerError("排程回溯失败")
        a, b, c = chosen
        # 同一起点按 单条 -> 双条 -> 三条 的顺序给出操作步骤
        if a > 0:
            raw_steps.append((i, i, a))
        if b > 0:
            raw_steps.append((i, i + 1, b))
        if c > 0:
            raw_steps.append((i, i + 2, c))
        p, q = q + b + c, c
        i += 1

    steps: List[Dict[str, int]] = []
    light_total = 0
    for left, right, seconds in raw_steps:
        length = right - left + 1
        step_total = seconds + MOVE_SECONDS
        light_total += seconds
        steps.append(
            {
                "start": left + 1,
                "end": right + 1,
                "length": length,
                "seconds": seconds,
                "light_seconds": seconds,
                "move_seconds": MOVE_SECONDS,
                "step_total": step_total,
            }
        )

    move_total = MOVE_SECONDS * len(steps)
    return {
        "steps": steps,
        "steps_count": len(steps),
        "light_total": light_total,
        "move_total": move_total,
        "total_seconds": light_total + move_total,
        "optimal_total": best_total,
        "optimal": best_total == light_total + move_total,
    }


def actual_totals(records: Sequence[Sequence[object]], n: int) -> List[int]:
    """根据实曝记录计算每条条带的累计受光整秒数。

    records 每项为 ``(start_1based, end_1based, seconds)``。
    """
    totals = [0] * n
    for start, end, seconds in records:
        for idx in range(int(start) - 1, int(end)):
            if 0 <= idx < n:
                totals[idx] += int(seconds)
    return totals


def remaining(targets: Sequence[int], actual: Sequence[int]) -> List[int]:
    """剩余需补 = 目标 - 实曝；超量分量为负（由调用方判定）。"""
    return [int(t) - int(a) for t, a in zip(targets, actual)]


def validate_record_content(
    n: int,
    op_no: object,
    start: object,
    end: object,
    seconds: object,
    strips: Sequence[object] | None = None,
) -> Tuple[int, int, int, int]:
    """校验一条实曝登记内容，返回规范化的 ``(op_no, start, end, seconds)``（条带 1-based）。

    支持两种区间表达：``start/end`` 两个端点，或 ``strips`` 条带编号列表
    （必须恰好构成连续 1~3 条）。任何不合法内容抛出 ``PlannerError``。
    """
    try:
        op = int(op_no)
    except (TypeError, ValueError) as exc:
        raise PlannerError("操作号必须是正整数") from exc
    if op < 1:
        raise PlannerError("操作号必须是正整数")

    if strips is not None and len(strips) > 0:
        try:
            ids = sorted({int(x) for x in strips})
        except (TypeError, ValueError) as exc:
            raise PlannerError("实际照到的条带编号必须是整数") from exc
        raw_count = len(list(strips))
        if len(ids) != raw_count or len(ids) < 1 or len(ids) > MAX_INTERVAL_LEN:
            raise PlannerError("遮光板每次只能露出连续的 1~3 条")
        if ids != list(range(ids[0], ids[-1] + 1)):
            raise PlannerError("实际照到的条带必须连续")
        start_v, end_v = ids[0], ids[-1]
    else:
        try:
            start_v = int(start)
            end_v = int(end)
        except (TypeError, ValueError) as exc:
            raise PlannerError("请选择实际露出的起始条带和结束条带") from exc

    if not (1 <= start_v <= n and 1 <= end_v <= n):
        raise PlannerError(f"条带编号必须在 1~{n} 之间")
    if start_v > end_v:
        raise PlannerError("起始条带不能晚于结束条带")
    length = end_v - start_v + 1
    if length > MAX_INTERVAL_LEN:
        raise PlannerError("遮光板每次只能露出连续的 1~3 条")

    if isinstance(seconds, bool):
        raise PlannerError("实曝秒数必须是非负整数")
    try:
        if isinstance(seconds, str):
            text = seconds.strip()
            if not text or not text.lstrip("+").isdigit():
                raise PlannerError(f"实曝秒数必须是整秒数，收到：{seconds!r}")
            secs = int(text)
        else:
            secs = int(seconds)
    except (TypeError, ValueError) as exc:
        raise PlannerError("实曝秒数必须是整秒数") from exc
    if secs < 0:
        raise PlannerError("实曝秒数不能为负数")
    if secs > 100000:
        raise PlannerError("实曝秒数超出合理范围")
    return op, start_v, end_v, secs


def content_key(op_no: int, start: int, end: int, seconds: int) -> str:
    """同号同内容判定用的规范化键。"""
    return f"op{op_no}|strips{start}-{end}|sec{seconds}"
