"""Unit tests for billing reconciliation (pure time math, no scheduler)."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from app.billing import (
    BillLine,
    LeaseSegment,
    dt_to_us,
    reconcile,
    us_to_iso,
)

S = 1_000_000  # microseconds per second

T0 = dt_to_us(datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc))


def us(offset_seconds: float) -> int:
    return T0 + int(round(offset_seconds * S))


def actual(job: str, start: float, end: float, cores: int, node: int = 0,
           state: str = "succeeded") -> LeaseSegment:
    return LeaseSegment(
        job_id=job, numa_node=node, start_us=us(start), end_us=us(end),
        cores=cores, state=state, released=True,
    )


def bill(job: str, start: float, end: float, cores: int, node: int = 0) -> BillLine:
    return BillLine(
        job_id=job, numa_node=node, start_us=us(start), end_us=us(end),
        cores=cores,
    )


def run(actuals, bills, start: float = 0.0, end: float = 100.0,
        observed_from: float = -10.0, observed_to: float = 200.0) -> dict:
    return reconcile(
        window_start_us=us(start),
        window_end_us=us(end),
        observed_from_us=us(observed_from),
        observed_to_us=us(observed_to),
        actual_segments=actuals,
        bill_lines=bills,
    )


class ReconcileTests(unittest.TestCase):
    def test_exact_match_has_no_corrections(self):
        result = run([actual("j1", 10, 20, 2)], [bill("j1", 10, 20, 2)])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["corrections"], [])
        self.assertTrue(result["verification"]["ok"])
        self.assertEqual(result["totals"]["delta_core_seconds"], 0.0)

    def test_same_total_core_seconds_but_different_segments_is_detected(self):
        # Both sides have 2 cores * 20 s = 40 core-s, but the interval differs.
        actual_lines = [actual("j1", 10, 30, 2)]
        bill_lines = [bill("j1", 20, 40, 2)]
        result = run(actual_lines, bill_lines)
        self.assertEqual(
            result["totals"]["bill_core_seconds"],
            result["totals"]["actual_core_seconds"],
        )
        # The original bill is wrong on both sub-segments even though the
        # totals agree; this is exactly what a totals-only check misses.
        self.assertNotEqual(result["corrections"], [])
        corrections = result["corrections"]
        self.assertEqual(len(corrections), 2)
        self.assertEqual(
            [(c["start"], c["end"], c["cores"]) for c in corrections],
            [(us_to_iso(us(10)), us_to_iso(us(20)), 2),
             (us_to_iso(us(30)), us_to_iso(us(40)), -2)],
        )
        self.assertEqual(result["totals"]["correction_core_seconds"], 0.0)
        self.assertTrue(result["verification"]["ok"])

    def test_missing_bill_is_supplemented(self):
        result = run([actual("j1", 0, 10, 3)], [])
        self.assertEqual(len(result["corrections"]), 1)
        line = result["corrections"][0]
        self.assertEqual((line["job_id"], line["numa_node"], line["cores"]),
                         ("j1", 0, 3))
        self.assertEqual(line["kind"], "补收")
        self.assertEqual(result["totals"]["delta_core_seconds"], 30.0)

    def test_overbilled_is_credited(self):
        result = run([], [bill("j1", 0, 10, 2)])
        line = result["corrections"][0]
        self.assertEqual(line["cores"], -2)
        self.assertEqual(line["kind"], "冲减")
        self.assertEqual(result["totals"]["delta_core_seconds"], -20.0)
        self.assertEqual(result["verification"]["residual_core_seconds"], 0.0)

    def test_overlapping_bill_lines_add_up(self):
        # Two overlapping bill lines for the same job: 2 cores on 10-30 and
        # 1 core on 20-40 -> billed 2 on 10-20, 3 on 20-30, 1 on 30-40.
        bills = [bill("j1", 10, 30, 2), bill("j1", 20, 40, 1)]
        actuals = [actual("j1", 10, 30, 2), actual("j1", 20, 40, 1)]
        result = run(actuals, bills)
        self.assertEqual(result["corrections"], [])
        self.assertTrue(result["verification"]["ok"])
        self.assertEqual(result["totals"]["bill_core_seconds"], 60.0)

    def test_overlapping_bill_lines_combine_before_comparison(self):
        # Bill has two overlapping halves (1 + 1 core) whose sum matches the
        # actual 2-core interval; a naive line-by-line check would flag both.
        bills = [bill("j1", 0, 20, 1), bill("j1", 0, 20, 1)]
        result = run([actual("j1", 0, 20, 2)], bills)
        self.assertEqual(result["corrections"], [])
        self.assertTrue(result["verification"]["ok"])

    def test_clipping_to_window(self):
        result = run(
            [actual("j1", -50, 50, 4)],
            [bill("j1", -50, 50, 4)],
            start=0, end=100, observed_from=-100, observed_to=200,
        )
        self.assertEqual(result["window_seconds"], 100.0)
        self.assertEqual(result["totals"]["actual_core_seconds"], 200.0)
        self.assertEqual(result["actual_segments"][0]["start"], us_to_iso(us(0)))
        self.assertEqual(result["actual_segments"][0]["end"], us_to_iso(us(50)))
        self.assertEqual(result["corrections"], [])

    def test_window_before_observation_cannot_reconcile(self):
        result = run([], [], start=-20, end=10, observed_from=0)
        self.assertEqual(result["status"], "cannot_reconcile")
        self.assertIn("已观测", result["reason"])
        self.assertEqual(result["corrections"], [])

    def test_window_after_observation_cannot_reconcile(self):
        result = run([], [], start=0, end=300, observed_to=200)
        self.assertEqual(result["status"], "cannot_reconcile")
        self.assertIn("取数时刻", result["reason"])

    def test_window_starting_after_snapshot_cannot_reconcile(self):
        # Empty-end path: effective end == snapshot, start is still in future.
        result = run([], [], start=250, end=200, observed_to=200)
        self.assertEqual(result["status"], "cannot_reconcile")
        self.assertIn("尚未开始", result["reason"])
        self.assertEqual(result["corrections"], [])

    def test_open_ended_segment_counts_until_snapshot(self):
        seg = LeaseSegment(
            job_id="j1", numa_node=0, start_us=us(0), end_us=us(50),
            cores=2, state="running", released=False, open_ended=True,
        )
        result = run([seg], [], start=0, end=50, observed_to=200)
        self.assertEqual(result["totals"]["actual_core_seconds"], 100.0)

    def test_core_seconds_of_partially_overlapping_corrections(self):
        # Actual 1 core 0-100, bill 1 core 0-40 and 60-100. Corrections cover
        # 40-60 with +1 core -> 20 core-seconds.
        bills = [bill("j1", 0, 40, 1), bill("j1", 60, 100, 1)]
        result = run([actual("j1", 0, 100, 1)], bills)
        self.assertEqual(len(result["corrections"]), 1)
        line = result["corrections"][0]
        self.assertEqual(line["cores"], 1)
        self.assertEqual(line["core_seconds"], 20.0)

    def test_merged_bill_reverification_is_clean(self):
        actuals = [actual("j1", 0, 30, 2), actual("j2", 10, 50, 1)]
        bills = [bill("j1", 5, 35, 2), bill("j2", 0, 10, 1),
                 bill("j2", 10, 20, -1)]
        result = run(actuals, bills)
        self.assertTrue(result["verification"]["ok"])
        self.assertEqual(result["verification"]["residual_segments"], [])
        self.assertEqual(result["verification"]["residual_core_seconds"], 0.0)

    def test_negative_bill_line_and_positive_actual(self):
        result = run([actual("j1", 0, 10, 1)], [bill("j1", 0, 10, 1),
                                                bill("j1", 0, 10, -1)])
        self.assertEqual(result["corrections"][0]["cores"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
