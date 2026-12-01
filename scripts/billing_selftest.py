#!/usr/bin/env python3
"""End-to-end self-test for billing reconciliation (stdlib urllib only).

Run against a live service (native uvicorn or Docker Compose)::

    python3 scripts/billing_selftest.py --base-url http://127.0.0.1:8000 \
        --report evidence/billing_selftest_report.json

Checks:

  0. /docs + OpenAPI expose the billing route (both prefixes).
  1. Jobs expose the lease interval (acquisition .. release) used for billing.
  2. Equal total core-seconds but a shifted interval is still detected, and a
     supplement + credit pair is produced (逐段核对，不能只看总核秒).
  3. Cancel during startup still bills the occupied interval (cores were
     reserved from acquisition to release), and a missing bill line yields a
     positive supplement.
  4. Merging the returned correction lines into the original bill and
     re-reconciling the same window leaves no residual (冲正后复核).
  5. Overlapping bill lines add their core counts; an unknown job line is
     credited; a partially billed interval is supplemented.
  6. A window outside what this process has observed is reported as
     cannot_reconcile.
  7. An empty end reconciles to the snapshot instant, a job still running is
     counted open-ended, and the snapshot keeps being taken while other jobs
     acquire/release cores normally.
  8. A queued job (no lease yet) contributes no occupancy.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

TERMINAL = {"succeeded", "cancelled", "failed"}


# --------------------------------------------------------------------- HTTP
class Client:
    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")

    def request(self, method: str, path: str, body=None, timeout: float = 30.0):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(
            self.base + path, data=data, method=method, headers=headers
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                try:
                    return resp.status, json.loads(raw) if raw else None
                except json.JSONDecodeError:
                    return resp.status, raw
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"detail": raw}
        except Exception as exc:  # connection errors etc.
            return 0, {"_connection_error": repr(exc)}

    def wait_health(self, deadline_s: float = 40.0) -> dict:
        t0 = time.time()
        last = None
        while time.time() - t0 < deadline_s:
            status, body = self.request("GET", "/health", timeout=3)
            if status == 200 and isinstance(body, dict) and body.get("status") == "ok":
                return body
            last = (status, body)
            time.sleep(0.25)
        raise RuntimeError(f"health check failed after {deadline_s}s: {last}")

    def submit(self, duration: float, cores: int, name: str) -> dict:
        status, body = self.request(
            "POST", "/api/jobs",
            {"duration_seconds": duration, "physical_cores": cores, "name": name},
        )
        if status != 201:
            raise RuntimeError(f"POST /api/jobs -> {status}: {body}")
        return body

    def get(self, job_id: str) -> dict:
        status, body = self.request("GET", f"/api/jobs/{job_id}")
        if status != 200:
            raise RuntimeError(f"GET /api/jobs/{job_id} -> {status}: {body}")
        return body

    def wait_state(self, job_id: str, states: set[str], timeout: float = 30.0) -> dict:
        t0 = time.time()
        job = self.get(job_id)
        while time.time() - t0 < timeout:
            job = self.get(job_id)
            if job["state"] in states:
                return job
            time.sleep(0.01)
        return job

    def wait_settled(self, job_id: str, timeout: float = 60.0) -> dict:
        """Terminal AND the runner has reaped the child / released the lease."""
        t0 = time.time()
        job = {}
        while time.time() - t0 < timeout:
            job = self.get(job_id)
            events = [ev["event"] for ev in job.get("events", [])]
            if job["state"] in TERMINAL and "cores_released" in events:
                return job
            time.sleep(0.03)
        return job

    def reconcile(self, start, end, bill) -> tuple[int, dict]:
        body = {"start": start, "bill": bill}
        if end is not None:
            body["end"] = end
        return self.request("POST", "/api/billing/reconcile", body)


class Report:
    def __init__(self) -> None:
        self.checks: list[dict] = []
        self.started = time.time()

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
        return ok

    def summary(self) -> tuple[int, int]:
        passed = sum(1 for c in self.checks if c["ok"])
        return passed, len(self.checks) - passed


# ---------------------------------------------------------------- utilities
def parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def shift(value: str, seconds: float) -> str:
    return iso(parse_iso(value) + timedelta(seconds=seconds))


def lease_interval(job: dict) -> tuple[str, str]:
    start = job.get("lease_acquired_at")
    end = job.get("lease_released_at")
    if not start or not end:
        raise AssertionError(
            f"job {job.get('id')} missing lease timestamps: "
            f"acquired={start} released={end}"
        )
    return start, end


def line(job_id: str, node: int, start: str, end: str, cores: int) -> dict:
    return {
        "job_id": job_id,
        "numa_node": node,
        "start": start,
        "end": end,
        "cores": cores,
    }


def corrections_as_bill(result: dict) -> list[dict]:
    return [
        line(c["job_id"], c["numa_node"], c["start"], c["end"], c["cores"])
        for c in result["corrections"]
    ]


# -------------------------------------------------------------------- tests
def check_surface(client: Client, rep: Report) -> None:
    print("\n== 0. /docs 与 OpenAPI 中的对账路由 ==")
    status, spec = client.request("GET", "/openapi.json", timeout=10)
    paths = set(spec.get("paths", {}).keys()) if isinstance(spec, dict) else set()
    required = {"/billing/reconcile", "/api/billing/reconcile"}
    rep.check("OpenAPI 暴露 /billing/reconcile 与 /api/billing/reconcile",
              status == 200 and required <= paths,
              f"status={status}, missing={sorted(required - paths)}")
    try:
        with urllib.request.urlopen(client.base + "/docs", timeout=10) as resp:
            html = resp.read().decode("utf-8", errors="replace")
        rep.check("GET /docs 返回 Swagger 页面（可在 /docs 演示对账）",
                  resp.status == 200 and "swagger" in html.lower(),
                  f"status={resp.status} bytes={len(html)}")
    except Exception as exc:  # noqa: BLE001
        rep.check("GET /docs 返回 Swagger 页面", False, repr(exc))


def test_shifted_equal_totals(client: Client, rep: Report) -> dict:
    print("\n== 1. 总核秒相同但时段有差：逐段识别 ==")
    job = client.submit(1.0, 1, "billing-shift")
    done = client.wait_settled(job["id"])
    rep.check("作业跑完且已释放整核", done["state"] == "succeeded",
              f"state={done['state']} reason={done.get('failure_reason')}")
    start, end = lease_interval(done)
    rep.check("作业回传租约起止（领核到归还）", bool(start and end),
              f"acquired={start} released={end}")

    time.sleep(0.7)  # make room so the shifted interval stays in the past
    delta = 0.4
    bill_start = shift(start, delta)
    bill_end = shift(end, delta)
    bill = [line(done["id"], 0, bill_start, bill_end, 1)]
    status, result = client.reconcile(start, bill_end, bill)
    rep.check("对账接口返回 200 / status=ok",
              status == 200 and result.get("status") == "ok",
              f"status={status} body={str(result)[:200]}")

    totals = result.get("totals") or {}
    rep.check("账单总核秒与实际总核秒相同（只看总量会被骗）",
              abs(totals.get("bill_core_seconds", -1)
                  - totals.get("actual_core_seconds", -2)) <= 1e-6,
              f"bill={totals.get('bill_core_seconds')} "
              f"actual={totals.get('actual_core_seconds')}")
    corr = result.get("corrections") or []
    kinds = sorted(c["kind"] for c in corr)
    rep.check("逐段核对后仍给出 2 条补正（补收 + 冲减）",
              len(corr) == 2 and kinds == ["冲减", "补收"],
              json.dumps(corr, ensure_ascii=False))
    rep.check("补正行合计核秒为 0，并入原账后复核无差异",
              (result.get("verification") or {}).get("ok") is True
              and (result.get("verification") or {}).get("residual_segments") == [],
              json.dumps(result.get("verification"), ensure_ascii=False)[:300])

    # The same window and bill must be reproducible byte-for-byte.
    status2, result2 = client.reconcile(start, bill_end, bill)
    rep.check("同一账单/同一时段重复对账结果一致",
              status2 == 200 and result2.get("corrections") == corr,
              f"status={status2}")
    return {
        "job_id": done["id"],
        "start": start,
        "end": end,
        "bill_end": bill_end,
        "corrections": corr,
        "totals": totals,
    }


def test_startup_cancel(client: Client, rep: Report) -> dict:
    print("\n== 2. 启动中取消：占核照计，漏收补收 ==")
    job = client.submit(30.0, 1, "billing-cancel-startup")
    jid = job["id"]
    # Cancel as soon as cores are reserved (starting/running); with
    # JOB_STARTUP_GATE_DELAY_MS>0 this deterministically lands pre-gate.
    seen = client.wait_state(jid, {"starting", "running"}, timeout=10)
    status, cancel_resp = client.request("POST", f"/api/jobs/{jid}/cancel")
    rep.check("取消在启动/运行阶段受理", status == 200
              and (cancel_resp or {}).get("cancel_accepted") is True,
              f"status={status} state_at_cancel={seen.get('state')}")
    done = client.wait_settled(jid)
    events = [ev["event"] for ev in done.get("events", [])]
    rep.check("作业终态 cancelled 且先回收后释放",
              done["state"] == "cancelled"
              and "child_reaped" in events and "cores_released" in events,
              f"state={done['state']} events={events}")
    start, end = lease_interval(done)
    occupied = (parse_iso(end) - parse_iso(start)).total_seconds()
    rep.check("取消作业仍记录了非零占核时段（启动/回收照计）",
              occupied > 0,
              f"acquired={start} released={end} occupied={occupied:.3f}s")

    # The bill omits this job entirely -> the whole interval is a supplement.
    status, result = client.reconcile(start, end, [])
    corr = result.get("corrections") or []
    rep.check("漏收的取消作业得到 1 条补收行",
              status == 200 and len(corr) == 1 and corr[0]["cores"] == 1
              and corr[0]["kind"] == "补收",
              json.dumps(corr, ensure_ascii=False))
    rep.check("补收行时段与租约时段一致",
              bool(corr) and corr[0]["start"] == start and corr[0]["end"] == end,
              f"correction={corr[0] if corr else None}")
    rep.check("复核后无差异",
              (result.get("verification") or {}).get("ok") is True,
              json.dumps(result.get("verification"), ensure_ascii=False)[:300])
    return {"job_id": jid, "start": start, "end": end, "corrections": corr}


def test_merge_and_recheck(client: Client, rep: Report, cancelled: dict) -> None:
    print("\n== 3. 把补正行并入原账后按同一时段复核 ==")
    start, end = cancelled["start"], cancelled["end"]
    merged_bill = corrections_as_bill({"corrections": cancelled["corrections"]})
    status, result = client.reconcile(start, end, merged_bill)
    corr = result.get("corrections") or []
    verification = result.get("verification") or {}
    rep.check("并入补收行后再次对账无任何补正行",
              status == 200 and corr == [],
              json.dumps(corr, ensure_ascii=False))
    rep.check("复核 verification.ok=true 且 residual=0",
              verification.get("ok") is True
              and verification.get("residual_core_seconds") == 0.0,
              json.dumps(verification, ensure_ascii=False)[:300])
    rep.check("合并后账单总核秒等于实际总核秒",
              abs((result.get("totals") or {}).get("delta_core_seconds", 1)) <= 1e-6,
              json.dumps(result.get("totals"), ensure_ascii=False))


def test_overlap_and_credit(client: Client, rep: Report) -> None:
    print("\n== 4. 重叠账单行相加 / 冲减 / 部分漏收 ==")
    job = client.submit(1.0, 2, "billing-two-cores")
    done = client.wait_settled(job["id"])
    start, end = lease_interval(done)
    jid = done["id"]

    # Two overlapping 1-core lines over the same interval must sum to the
    # actual 2 cores -> no correction at all.
    bill = [line(jid, 0, start, end, 1), line(jid, 0, start, end, 1)]
    status, result = client.reconcile(start, end, bill)
    rep.check("重叠账单行核数相加后与实际一致（无补正）",
              status == 200 and (result.get("corrections") or []) == [],
              json.dumps(result.get("corrections"), ensure_ascii=False))
    rep.check("重叠行叠加后总核秒匹配",
              abs((result.get("totals") or {}).get("delta_core_seconds", 1)) <= 1e-6,
              json.dumps(result.get("totals"), ensure_ascii=False))

    # An unknown job billed in this window must be fully credited.
    phantom = "no-such-job-0000"
    status, result = client.reconcile(
        start, end, [line(jid, 0, start, end, 2),
                     line(phantom, 0, start, end, 3)])
    corr = result.get("corrections") or []
    rep.check("不存在的作业行被整段冲减（-3 核）",
              status == 200 and len(corr) == 1
              and corr[0]["job_id"] == phantom and corr[0]["cores"] == -3
              and corr[0]["kind"] == "冲减",
              json.dumps(corr, ensure_ascii=False))

    # Only half the interval billed -> supplement the other half.
    midpoint = iso(parse_iso(start) + (parse_iso(end) - parse_iso(start)) / 2)
    status, result = client.reconcile(
        start, end, [line(jid, 0, start, midpoint, 2)])
    corr = result.get("corrections") or []
    rep.check("只计了前半段时对后半段补收 2 核",
              status == 200 and len(corr) == 1
              and corr[0]["cores"] == 2 and corr[0]["start"] == midpoint
              and corr[0]["kind"] == "补收",
              json.dumps(corr, ensure_ascii=False))

    # A negative (credit) bill line on top of a correct line is corrected up.
    status, result = client.reconcile(
        start, end, [line(jid, 0, start, end, 2),
                     line(jid, 0, start, end, -1)])
    corr = result.get("corrections") or []
    rep.check("账单里已有的负核数（冲减）行按净额核对，缺额补 1 核",
              status == 200 and len(corr) == 1 and corr[0]["cores"] == 1,
              json.dumps(corr, ensure_ascii=False))


def test_cannot_reconcile(client: Client, rep: Report) -> None:
    print("\n== 5. 超出已观测时段：报告无法核对 ==")
    status, base = client.reconcile(iso(datetime.now(timezone.utc)),
                                    iso(datetime.now(timezone.utc)
                                        + timedelta(seconds=30)), [])
    observed_from = base.get("observed_from")
    observed_to = base.get("observed_to")
    rep.check("基线响应带出已观测起止",
              status == 200 and bool(observed_from and observed_to),
              f"observed_from={observed_from} observed_to={observed_to}")

    early = iso(parse_iso(observed_from) - timedelta(seconds=5))
    status, result = client.reconcile(early, observed_from, [])
    rep.check("对账起点早于服务已观测起点 -> cannot_reconcile",
              status == 200 and result.get("status") == "cannot_reconcile"
              and "无法核对" in (result.get("reason") or ""),
              json.dumps(result.get("reason"), ensure_ascii=False))
    rep.check("无法核对时不下发补正行",
              (result.get("corrections") or []) == []
              and result.get("reconciled_start") is None,
              f"corrections={result.get('corrections')}")

    future = iso(datetime.now(timezone.utc) + timedelta(seconds=120))
    status, result = client.reconcile(observed_to, future, [])
    rep.check("对账终点晚于本次取数时刻 -> cannot_reconcile",
              status == 200 and result.get("status") == "cannot_reconcile"
              and "无法核对" in (result.get("reason") or ""),
              json.dumps(result.get("reason"), ensure_ascii=False))


def test_open_end_and_queue(client: Client, rep: Report, eligible: int) -> None:
    print("\n== 6. 结束留空结到取数时刻 / 运行中照常领还 / 排队未领核不计 ==")
    # One long job takes every eligible core of a node, so it is both the
    # open-ended running job and the resource holder that forces queueing.
    holder = client.submit(6.0, eligible, "billing-holder")
    holder_live = client.wait_state(holder["id"], {"running"}, timeout=20)
    events = [ev["event"] for ev in holder_live.get("events", [])]
    rep.check("长作业已进入 running 且持有全部整核",
              holder_live["state"] == "running"
              and bool(holder_live.get("lease_acquired_at"))
              and len(holder_live.get("allocated_cores") or []) == eligible,
              f"state={holder_live['state']} "
              f"allocated={len(holder_live.get('allocated_cores') or [])} "
              f"events_tail={events[-2:]}")
    acquired = holder_live["lease_acquired_at"]

    waiter = client.submit(1.0, 1, "billing-queued")
    queued = client.wait_state(waiter["id"], {"queued"}, timeout=5)
    rep.check("资源耗尽后的作业处于 queued 且无租约",
              queued["state"] == "queued"
              and queued.get("lease_acquired_at") is None,
              f"state={queued['state']} "
              f"lease_acquired_at={queued.get('lease_acquired_at')}")

    # Reconcile to "now" with the end empty.  The running holder must be
    # counted open-ended up to the snapshot instant; the queued job must not
    # appear in the actual segments at all.
    status, result = client.reconcile(acquired, None, [])
    segments = result.get("actual_segments") or []
    actual_ids = [s["job_id"] for s in segments]
    rep.check("结束留空 -> 结到本次取数时刻",
              status == 200 and result.get("status") == "ok"
              and result.get("reconciled_end") == result.get("observed_to"),
              f"reconciled_end={result.get('reconciled_end')} "
              f"observed_to={result.get('observed_to')}")
    holder_seg = next((s for s in segments
                       if s["job_id"] == holder["id"]), None)
    rep.check("运行中作业按 open_ended 计入到取数时刻",
              holder_seg is not None and holder_seg["open_ended"] is True
              and holder_seg["end"] == result.get("observed_to")
              and holder_seg["cores"] == eligible,
              json.dumps(holder_seg, ensure_ascii=False))
    rep.check("排队作业未领核 -> 不进入实际占核段",
              waiter["id"] not in actual_ids,
              f"actual_ids={actual_ids}")
    corr_ids = [c["job_id"] for c in result.get("corrections") or []]
    rep.check("运行中占核作业的漏收产生补收行",
              corr_ids == [holder["id"]],
              f"correction_job_ids={corr_ids}")

    # Cancel the holder and let the waiter run; jobs keep acquiring and
    # releasing normally while we reconcile.
    status_c, _ = client.request("POST", f"/api/jobs/{holder['id']}/cancel")
    rep.check("对账期间作业照常取消", status_c == 200, f"status={status_c}")
    holder_done = client.wait_settled(holder["id"], timeout=90)
    waiter_done = client.wait_settled(waiter["id"], timeout=90)
    rep.check("排队作业随后领核并跑完（租约从领核时开始）",
              waiter_done["state"] == "succeeded"
              and bool(waiter_done.get("lease_acquired_at"))
              and parse_iso(waiter_done["lease_acquired_at"])
              >= parse_iso(holder_done["lease_released_at"]),
              f"state={waiter_done['state']} "
              f"waiter_acquired={waiter_done.get('lease_acquired_at')} "
              f"holder_released={holder_done.get('lease_released_at')}")

    # Reconcile the waiter's own interval: exactly one actual segment.
    ws, we = lease_interval(waiter_done)
    status, result = client.reconcile(ws, we, [line(waiter["id"], 0, ws, we, 1)])
    ids = {s["job_id"] for s in result.get("actual_segments") or []}
    rep.check("按排队作业实际领核时段对账无差异",
              status == 200 and ids == {waiter["id"]}
              and (result.get("corrections") or []) == [],
              f"actual_ids={sorted(ids)} "
              f"corrections={result.get('corrections')}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--report", default=None)
    args = ap.parse_args()

    client = Client(args.base_url)
    rep = Report()
    print(f"Billing self-test against {args.base_url} "
          f"(python {sys.version.split()[0]})")
    health = client.wait_health()
    print(f"health: {json.dumps(health, ensure_ascii=False)}")

    status, topo = client.request("GET", "/api/topology", timeout=10)
    if status != 200:
        print(f"FATAL: topology {status}: {topo}")
        return 2
    eligible = max((n["eligible_whole_cores"] for n in topo["nodes"]), default=0)
    print(f"eligible whole cores for holder test: {eligible}")
    if eligible < 1:
        print("FATAL: no eligible whole cores; cannot run billing self-test")
        return 2

    check_surface(client, rep)
    shifted = test_shifted_equal_totals(client, rep)
    cancelled = test_startup_cancel(client, rep)
    test_merge_and_recheck(client, rep, cancelled)
    test_overlap_and_credit(client, rep)
    test_cannot_reconcile(client, rep)
    test_open_end_and_queue(client, rep, min(eligible, 6))

    passed, failed = rep.summary()
    elapsed = time.time() - rep.started
    print(f"\n{'=' * 68}\nBILLING SELF-TEST SUMMARY: {passed} passed, "
          f"{failed} failed, elapsed {elapsed:.1f}s")
    if args.report:
        path = Path(args.report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(
            {
                "base_url": args.base_url,
                "elapsed_seconds": elapsed,
                "passed": passed,
                "failed": failed,
                "shifted_equal_totals": shifted,
                "startup_cancel": cancelled,
                "checks": rep.checks,
            },
            ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"report written to {args.report}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
