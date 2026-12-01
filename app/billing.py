"""Billing reconciliation for whole-core leases.

The scheduler records, for every job that actually received whole cores, the
wall-clock interval from **lease acquisition** (the moment the cores are
reserved, before the benchmark child is spawned) to **lease release** (after
the child has exited and been reaped).  Queued jobs never acquire a lease and
therefore contribute no occupancy; occupancy during startup, the start gate,
cancellation and reclamation *does* count because the cores are reserved for
that whole interval.

A bill is a list of signed whole-core lines: job id, NUMA node, UTC start/end
and a core count (negative lines are credits).  Where several bill lines
overlap, their core counts add up.  The same is true for leases (on this
scheduler a job has at most one lease at a time, but the math does not assume
that).

Reconciliation clips both the bill and the lease intervals to the requested
UTC window, then compares the two piecewise-constant core-count functions on
every elementary interval between breakpoints.  Comparing only total
core-seconds is not enough: two bills can have the same total while charging
the wrong intervals.  The difference on each elementary interval is emitted
as a correction line (positive = supplement / 补收, negative = credit / 冲减).
Appending those lines to the original bill makes the merged bill equal the
actual occupancy on every segment, which is re-verified before responding.

All timestamps are handled as integer microseconds since the Unix epoch so
that boundaries returned by the API can be fed back verbatim without float
rounding artefacts.
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Iterable, Sequence

US_PER_SECOND = 1_000_000


# --------------------------------------------------------------------- time
def dt_to_us(value: datetime) -> int:
    """Convert a datetime to integer microseconds since the Unix epoch.

    Naive datetimes are interpreted as UTC (the API documents UTC input).
    """
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc)
    return calendar.timegm(value.utctimetuple()) * US_PER_SECOND + value.microsecond


def epoch_to_us(value: float) -> int:
    return int(round(value * US_PER_SECOND))


def us_to_iso(value: int) -> str:
    seconds, micros = divmod(int(value), US_PER_SECOND)
    dt = datetime.fromtimestamp(seconds, tz=timezone.utc).replace(microsecond=micros)
    return dt.isoformat(timespec="microseconds")


def _round_core_seconds(core_us: int) -> float:
    return round(core_us / US_PER_SECOND, 6)


# --------------------------------------------------------------------- data
@dataclass(frozen=True)
class LeaseSegment:
    """Actual occupancy of one job's whole-core lease."""

    job_id: str
    numa_node: int
    start_us: int
    end_us: int
    cores: int
    state: str = ""
    released: bool = True
    open_ended: bool = False


@dataclass(frozen=True)
class BillLine:
    """One line of the submitted benchmark bill (cores may be negative)."""

    job_id: str
    numa_node: int
    start_us: int
    end_us: int
    cores: int


# ------------------------------------------------------------------ helpers
def _clip(start: int, end: int, window_start: int, window_end: int) -> tuple[int, int] | None:
    lo = max(start, window_start)
    hi = min(end, window_end)
    if hi <= lo:
        return None
    return lo, hi


def _bump(counts: dict[tuple[str, int], int], key: tuple[str, int], delta: int) -> None:
    value = counts.get(key, 0) + delta
    if value:
        counts[key] = value
    else:
        counts.pop(key, None)


def _piecewise_delta(
    actual: Sequence[LeaseSegment],
    bill: Sequence[BillLine],
    window_start: int,
    window_end: int,
) -> tuple[list[tuple[int, int, tuple[str, int], int]], int, int]:
    """Compare actual vs billed core counts on every elementary interval.

    Returns ``(records, actual_core_us, bill_core_us)`` where each record is
    ``(start_us, end_us, (job_id, numa_node), delta_cores)`` with
    ``delta = actual - bill`` on that interval.
    """
    actual_starts: dict[int, list[LeaseSegment]] = defaultdict(list)
    actual_ends: dict[int, list[LeaseSegment]] = defaultdict(list)
    for line in actual:
        actual_starts[line.start_us].append(line)
        actual_ends[line.end_us].append(line)

    bill_starts: dict[int, list[BillLine]] = defaultdict(list)
    bill_ends: dict[int, list[BillLine]] = defaultdict(list)
    for line in bill:
        bill_starts[line.start_us].append(line)
        bill_ends[line.end_us].append(line)

    points = {window_start, window_end}
    points.update(actual_starts)
    points.update(actual_ends)
    points.update(bill_starts)
    points.update(bill_ends)
    ordered = sorted(p for p in points if window_start <= p <= window_end)

    active_actual: dict[tuple[str, int], int] = {}
    active_bill: dict[tuple[str, int], int] = {}
    records: list[tuple[int, int, tuple[str, int], int]] = []
    actual_core_us = 0
    bill_core_us = 0

    for idx in range(len(ordered) - 1):
        here = ordered[idx]
        after = ordered[idx + 1]
        # Half-open intervals [start, end): remove ending lines, add starting
        # lines, then measure the interval to the next breakpoint.
        for line in actual_ends.get(here, ()):
            _bump(active_actual, (line.job_id, line.numa_node), -line.cores)
        for line in actual_starts.get(here, ()):
            _bump(active_actual, (line.job_id, line.numa_node), line.cores)
        for line in bill_ends.get(here, ()):
            _bump(active_bill, (line.job_id, line.numa_node), -line.cores)
        for line in bill_starts.get(here, ()):
            _bump(active_bill, (line.job_id, line.numa_node), line.cores)

        duration = after - here
        if duration <= 0:
            continue
        actual_core_us += sum(active_actual.values()) * duration
        bill_core_us += sum(active_bill.values()) * duration
        for key in set(active_actual) | set(active_bill):
            delta = active_actual.get(key, 0) - active_bill.get(key, 0)
            if delta:
                records.append((here, after, key, delta))

    return records, actual_core_us, bill_core_us


def _coalesce(
    records: Iterable[tuple[int, int, tuple[str, int], int]]
) -> list[dict]:
    """Merge adjacent elementary intervals with the same per-job delta."""
    per_key: dict[tuple[str, int], dict] = {}
    out: list[dict] = []
    for start_us, end_us, key, delta in records:
        previous = per_key.get(key)
        if (
            previous is not None
            and previous["end_us"] == start_us
            and previous["cores"] == delta
        ):
            previous["end_us"] = end_us
            continue
        record = {
            "job_id": key[0],
            "numa_node": key[1],
            "start_us": start_us,
            "end_us": end_us,
            "cores": delta,
        }
        per_key[key] = record
        out.append(record)
    out.sort(key=lambda r: (r["start_us"], r["end_us"], r["job_id"], r["numa_node"]))
    return out


def _cannot(reason: str, *, requested_start: str, requested_end: str,
            observed_from: str, observed_to: str) -> dict:
    return {
        "status": "cannot_reconcile",
        "reason": reason,
        "requested_start": requested_start,
        "requested_end": requested_end,
        "reconciled_start": None,
        "reconciled_end": None,
        "observed_from": observed_from,
        "observed_to": observed_to,
        "window_seconds": None,
        "bill_lines": [],
        "actual_segments": [],
        "corrections": [],
        "totals": None,
        "verification": None,
    }


def _line_out(job_id: str, numa_node: int, start_us: int, end_us: int,
              cores: int) -> dict:
    return {
        "job_id": job_id,
        "numa_node": numa_node,
        "start": us_to_iso(start_us),
        "end": us_to_iso(end_us),
        "cores": cores,
    }


# --------------------------------------------------------------- reconcile
def reconcile(
    *,
    window_start_us: int,
    window_end_us: int,
    observed_from_us: int,
    observed_to_us: int,
    actual_segments: Sequence[LeaseSegment],
    bill_lines: Sequence[BillLine],
) -> dict:
    """Reconcile a bill against one atomic lease snapshot.

    ``window_end_us`` is the effective end (the caller substitutes the snapshot
    instant when the request leaves the end empty).  The result is a plain
    dict ready for the API response model.
    """
    requested_start = us_to_iso(window_start_us)
    requested_end = us_to_iso(window_end_us)
    observed_from = us_to_iso(observed_from_us)
    observed_to = us_to_iso(observed_to_us)

    if window_start_us < observed_from_us:
        return _cannot(
            f"对账起点 {requested_start} 早于本服务已观测起点 {observed_from}，"
            "超出可核对时段，无法核对",
            requested_start=requested_start,
            requested_end=requested_end,
            observed_from=observed_from,
            observed_to=observed_to,
        )
    if window_end_us > observed_to_us:
        return _cannot(
            f"对账终点 {requested_end} 晚于本次取数时刻 {observed_to}，"
            "超出本服务已观测时段，无法核对",
            requested_start=requested_start,
            requested_end=requested_end,
            observed_from=observed_from,
            observed_to=observed_to,
        )
    if window_start_us > window_end_us:
        return _cannot(
            f"对账起点 {requested_start} 晚于本次取数时刻 {observed_to}，"
            "该时段尚未开始，无法核对",
            requested_start=requested_start,
            requested_end=requested_end,
            observed_from=observed_from,
            observed_to=observed_to,
        )
    if window_end_us < window_start_us:
        return _cannot(
            f"对账起止无效：起点 {requested_start} 晚于终点 {requested_end}",
            requested_start=requested_start,
            requested_end=requested_end,
            observed_from=observed_from,
            observed_to=observed_to,
        )

    # --- clip both sides to the reconciliation window -------------------
    actual_clipped: list[LeaseSegment] = []
    for segment in actual_segments:
        clipped = _clip(segment.start_us, segment.end_us, window_start_us, window_end_us)
        if clipped is None:
            continue
        actual_clipped.append(replace(segment, start_us=clipped[0], end_us=clipped[1]))

    bill_clipped: list[BillLine] = []
    for line in bill_lines:
        clipped = _clip(line.start_us, line.end_us, window_start_us, window_end_us)
        if clipped is None:
            continue
        bill_clipped.append(replace(line, start_us=clipped[0], end_us=clipped[1]))

    # --- piecewise comparison -------------------------------------------
    records, actual_core_us, bill_core_us = _piecewise_delta(
        actual_clipped, bill_clipped, window_start_us, window_end_us
    )
    corrections = _coalesce(records)

    corrections_out = []
    correction_core_us = 0
    for item in corrections:
        core_us = item["cores"] * (item["end_us"] - item["start_us"])
        correction_core_us += core_us
        corrections_out.append(
            {
                **_line_out(
                    item["job_id"], item["numa_node"],
                    item["start_us"], item["end_us"], item["cores"],
                ),
                "kind": "补收" if item["cores"] > 0 else "冲减",
                "core_seconds": _round_core_seconds(core_us),
            }
        )

    # --- verification: append corrections and re-compare ----------------
    merged_bill = list(bill_clipped) + [
        BillLine(
            job_id=item["job_id"],
            numa_node=item["numa_node"],
            start_us=item["start_us"],
            end_us=item["end_us"],
            cores=item["cores"],
        )
        for item in corrections
    ]
    residual_records, residual_actual_us, residual_bill_us = _piecewise_delta(
        actual_clipped, merged_bill, window_start_us, window_end_us
    )
    residual = _coalesce(residual_records)
    residual_core_seconds = _round_core_seconds(residual_actual_us - residual_bill_us)

    actual_out = [
        {
            **_line_out(s.job_id, s.numa_node, s.start_us, s.end_us, s.cores),
            "state": s.state,
            "released": s.released,
            "open_ended": s.open_ended,
        }
        for s in sorted(actual_clipped, key=lambda s: (s.start_us, s.end_us, s.job_id))
    ]
    bill_out = [
        _line_out(b.job_id, b.numa_node, b.start_us, b.end_us, b.cores)
        for b in bill_lines
    ]

    delta_core_us = actual_core_us - bill_core_us
    return {
        "status": "ok",
        "reason": None,
        "requested_start": requested_start,
        "requested_end": requested_end,
        "reconciled_start": us_to_iso(window_start_us),
        "reconciled_end": us_to_iso(window_end_us),
        "observed_from": observed_from,
        "observed_to": observed_to,
        "window_seconds": round((window_end_us - window_start_us) / US_PER_SECOND, 6),
        "bill_lines": bill_out,
        "actual_segments": actual_out,
        "corrections": corrections_out,
        "totals": {
            "bill_core_seconds": _round_core_seconds(bill_core_us),
            "actual_core_seconds": _round_core_seconds(actual_core_us),
            "delta_core_seconds": _round_core_seconds(delta_core_us),
            "correction_core_seconds": _round_core_seconds(correction_core_us),
        },
        "verification": {
            "ok": not residual and residual_core_seconds == 0.0,
            "merged_bill_line_count": len(bill_clipped) + len(corrections),
            "residual_segments": [
                _line_out(r["job_id"], r["numa_node"], r["start_us"],
                          r["end_us"], r["cores"])
                for r in residual
            ],
            "residual_core_seconds": residual_core_seconds,
        },
    }
