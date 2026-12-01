"""规划器单元测试：约束、最优性（与独立 Dijkstra 对拍）、确定性。"""

import heapq
import itertools
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.planner import (  # noqa: E402
    MOVE_SECONDS,
    PlannerError,
    actual_totals,
    intervals,
    normalize_targets,
    optimize,
    validate_record_content,
)


def dijkstra_optimal(targets):
    """独立的 Dijkstra 精确解，用于对拍扫描 DP。"""
    n = len(targets)
    ivs = intervals(n)
    start = tuple(targets)
    zero = (0,) * n
    dist = {start: 0}
    pq = [(0, start)]
    while pq:
        cost, rem = heapq.heappop(pq)
        if cost != dist.get(rem):
            continue
        if rem == zero:
            return cost
        for left, right in ivs:
            cap = min(rem[left:right + 1])
            for seconds in range(1, cap + 1):
                nxt = list(rem)
                for i in range(left, right + 1):
                    nxt[i] -= seconds
                state = tuple(nxt)
                nc = cost + seconds + MOVE_SECONDS
                if nc < dist.get(state, 10**9):
                    dist[state] = nc
                    heapq.heappush(pq, (nc, state))
    return None


class NormalizeTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(normalize_targets([0, 6]), [0, 6])
        self.assertEqual(normalize_targets("1, 2，3"), [1, 2, 3])
        self.assertEqual(normalize_targets(["2", "0", "6"]), [2, 0, 6])

    def test_invalid(self):
        for bad in ([], [7], [-1], [1, 2, 3, 4, 5, 6, 7], ["2.5"], ["x"], None):
            with self.assertRaises(PlannerError):
                normalize_targets(bad)

    def test_intervals_shape(self):
        ivs = intervals(6)
        self.assertEqual(len(ivs), 6 + 5 + 4)
        for left, right in ivs:
            self.assertTrue(1 <= right - left + 1 <= 3)
            self.assertGreaterEqual(left, 0)
            self.assertLess(right, 6)


class OptimizeTests(unittest.TestCase):
    def assert_plan_feasible(self, plan, targets):
        n = len(targets)
        cover = [0] * n
        for step in plan["steps"]:
            self.assertTrue(1 <= step["end"] - step["start"] + 1 <= 3)
            self.assertGreaterEqual(step["seconds"], 1)
            self.assertEqual(step["move_seconds"], 2)
            self.assertEqual(step["step_total"], step["seconds"] + 2)
            for i in range(step["start"] - 1, step["end"]):
                cover[i] += step["seconds"]
        self.assertEqual(cover, list(targets))
        self.assertEqual(
            plan["total_seconds"],
            sum(s["step_total"] for s in plan["steps"]),
        )
        self.assertEqual(plan["light_total"], sum(s["seconds"] for s in plan["steps"]))
        self.assertEqual(plan["move_total"], 2 * plan["steps_count"])
        self.assertTrue(plan["optimal"])

    def test_known_optima(self):
        cases = {
            (0,): 0,
            (1,): 3,
            (6,): 8,
            (0, 0, 0): 0,
            (1, 1, 1): 3,
            (2, 2, 2): 4,
            (3, 3, 3): 5,
            (6, 6, 6): 8,
            (1, 0, 1): 6,
            (6, 0, 6): 16,
            (2, 1, 2): 9,
            (3, 2, 3): 10,
            (2, 2, 0, 2, 2): 8,
            (2, 0, 2, 0, 2, 0): 12,  # 3 个单条 @2：(2+2)*3
        }
        for targets, want in cases.items():
            with self.subTest(targets=targets):
                plan = optimize(list(targets))
                self.assert_plan_feasible(plan, targets)
                self.assertEqual(
                    plan["total_seconds"], want,
                    msg=f"{targets}: got {plan['total_seconds']} steps={plan['steps']}",
                )
                self.assertEqual(plan["total_seconds"], dijkstra_optimal(list(targets)))

    def test_deterministic(self):
        for targets in ([6, 5, 4, 3, 2, 1], [1, 6, 1, 6, 1, 6], [3, 2, 3, 1, 6, 0]):
            first = optimize(targets)
            second = optimize(targets)
            self.assertEqual(
                [tuple((s["start"], s["end"], s["seconds"])) for s in first["steps"]],
                [tuple((s["start"], s["end"], s["seconds"])) for s in second["steps"]],
            )

    def test_cross_check_all_small_vectors(self):
        checked = 0
        for n, max_value in [(1, 6), (2, 6), (3, 5), (4, 3), (5, 2), (6, 2)]:
            for combo in itertools.product(range(max_value + 1), repeat=n):
                plan = optimize(list(combo))
                self.assert_plan_feasible(plan, combo)
                self.assertEqual(
                    plan["total_seconds"],
                    dijkstra_optimal(list(combo)),
                    msg=f"mismatch at {combo}",
                )
                checked += 1
        self.assertGreater(checked, 1000)

    def test_performance_worst_case(self):
        import time

        started = time.perf_counter()
        plan = optimize([6] * 6)
        elapsed = time.perf_counter() - started
        self.assert_plan_feasible(plan, [6] * 6)
        self.assertLess(elapsed, 1.0, f"planner too slow: {elapsed:.3f}s")


class RecordValidationTests(unittest.TestCase):
    def test_valid_start_end(self):
        self.assertEqual(validate_record_content(6, "1", "2", "3", "5"), (1, 2, 3, 5))

    def test_valid_strips_list(self):
        self.assertEqual(
            validate_record_content(6, 2, None, None, 3, strips=[3, 2, 4]),
            (2, 2, 4, 3),
        )

    def test_invalid(self):
        kwargs = dict(n=3, op_no=1, start=1, end=2, seconds=1)
        for mutate in [
            dict(op_no=0),
            dict(op_no="x"),
            dict(start=1, end=4),       # 超过 n
            dict(start=2, end=1),      # 反向
            dict(start=1, end=3, seconds="1.5"),
            dict(seconds=-1),
        ]:
            params = {**kwargs, **mutate}
            with self.assertRaises(PlannerError):
                validate_record_content(**params)
        with self.assertRaises(PlannerError):
            validate_record_content(3, 1, None, None, 1, strips=[1, 3])  # 不连续
        with self.assertRaises(PlannerError):
            validate_record_content(3, 1, None, None, 1, strips=[1, 2, 3, 4])  # 超 3 条

    def test_actual_totals(self):
        totals = actual_totals([(1, 3, 2), (2, 2, 5), (4, 5, 1)], 5)
        self.assertEqual(totals, [2, 7, 2, 1, 1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
