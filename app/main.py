"""FastAPI entry point for the CPU whole-core scheduling service.

Run locally (development / self-test)::

    .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000

Or with Docker Compose (see README).  Interactive API docs: /docs.

The service is intentionally single-process / single event-loop: the
in-memory scheduler and its core lease accounting live in one
:class:`~app.manager.JobManager`.  Do not run uvicorn with multiple workers.

Job/topology routes are registered on a router that is included both at the
root and at ``/api``, so every endpoint is reachable under both
``/jobs...`` and ``/api/jobs...``.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .billing import (
    BillLine,
    dt_to_us,
    reconcile,
    us_to_iso,
)
from .manager import JobManager
from .models import (
    BillingReconcileIn,
    BillingReconcileOut,
    CancelResponse,
    JobCreate,
    JobOut,
    TopologyOut,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("cpu_sched")

manager = JobManager()

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    await manager.start()
    logger.info("CPU core scheduler ready; docs at /docs")
    try:
        yield
    finally:
        await manager.aclose()


app = FastAPI(
    title="CPU 整核调度服务 / CPU Whole-Core Scheduler",
    version=__version__,
    description=(
        "为 Linux 压测机提供内置 CPU 基准的提交与整核调度。\n\n"
        "**调度规则**\n"
        "- 作业提交 `duration_seconds`（运行秒数）与 `physical_cores`（所需物理核数）。\n"
        "- 一份作业只领取**同一个 NUMA 节点**上的空闲**整核**（同核的全部在线逻辑 CPU）。\n"
        "- 同核的在线逻辑 CPU 必须全部位于服务进程亲和掩码内，否则该核不可分配；"
        "请求数超过任一 NUMA 节点可凑整核数时，作业以 `failed` 返回拒绝原因。\n"
        "- 调度器先绑核并回读校验，成功后才打开启动闸门派发跑分。\n"
        "- 启动中可取消；取消受理后即使绑核就绪也不会开跑。\n"
        "- 取消 / 绑核失败后，等待子进程退出并回收才释放核；"
        "资源释放后调度器立即唤醒，其他有足够空核的作业照常启动。\n\n"
        "**账单对账**\n"
        "- `POST /billing/reconcile`：按 UTC 起止核对账单与实际整核租约"
        "（领核到归还，启动/回收照计，排队未领核不计）。\n"
        "- 只计算与对账时段重叠的部分，重叠账单行核数相加；"
        "逐段比较而不是只比总核秒，返回补收 / 冲减行。\n"
        "- 结束时间留空结到本次取数时刻；超出已观测时段报告无法核对。\n\n"
        "作业接口同时挂在 `/jobs...` 与 `/api/jobs...` 下，拓扑为 `/topology` 与 `/api/topology`，"
        "对账为 `/billing/reconcile` 与 `/api/billing/reconcile`。"
    ),
    lifespan=lifespan,
    docs_url=None,  # custom /docs below serves vendored Swagger UI assets
    openapi_tags=[
        {"name": "jobs", "description": "CPU 基准作业的提交、查询与取消"},
        {"name": "system", "description": "健康检查与 CPU/NUMA 拓扑"},
        {
            "name": "billing",
            "description": (
                "压测账单对账：按实际整核租约（领核到归还）核对账单，"
                "输出逐段补收/冲减行；并入原账后同一时段复核应无差异。"
            ),
        },
    ],
)

# Vendored Swagger UI (app/static/swagger) so /docs works fully offline inside
# the Compose network / on a locked-down stress machine.
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/docs", include_in_schema=False)
async def custom_swagger_ui_html() -> HTMLResponse:
    return get_swagger_ui_html(
        openapi_url=app.openapi_url or "/openapi.json",
        title=f"{app.title} · Swagger UI",
        swagger_js_url="/static/swagger/swagger-ui-bundle.js",
        swagger_css_url="/static/swagger/swagger-ui.css",
        swagger_favicon_url="/static/swagger/favicon-32x32.png",
        swagger_ui_parameters={
            "docExpansion": "list",
            "defaultModelsExpandDepth": 1,
            "filter": True,
        },
    )


system_router = APIRouter(tags=["system"])
jobs_router = APIRouter(tags=["jobs"])
billing_router = APIRouter(tags=["billing"])


@system_router.get("/health", summary="健康检查")
async def health() -> dict:
    active, queued = manager.counts()
    return {
        "status": "ok",
        "service": "cpu-whole-core-scheduler",
        "version": __version__,
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "active_jobs": active,
        "queued_jobs": queued,
        "eligible_whole_cores": manager.topology.eligible_core_total,
    }


@system_router.get(
    "/topology",
    response_model=TopologyOut,
    summary="查看 CPU/NUMA 拓扑、亲和掩码与各节点空闲整核",
)
async def topology() -> dict:
    return manager.topology_out()


@jobs_router.post(
    "/jobs",
    response_model=JobOut,
    status_code=201,
    summary="提交一个 CPU 基准作业",
)
async def create_job(payload: JobCreate, request: Request) -> JobOut:
    try:
        job = manager.create_job(
            duration_seconds=payload.duration_seconds,
            physical_cores=payload.physical_cores,
            name=payload.name,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    logger.info(
        "accepted job=%s duration=%s cores=%s client=%s",
        job.id, payload.duration_seconds, payload.physical_cores,
        request.client.host if request.client else "?",
    )
    return manager.to_out(job)


@jobs_router.get(
    "/jobs",
    response_model=list[JobOut],
    summary="列出全部作业（最新在前）",
)
async def list_jobs() -> list[JobOut]:
    return [manager.to_out(j) for j in manager.list_jobs()]


@jobs_router.get(
    "/jobs/{job_id}",
    response_model=JobOut,
    summary="查询作业状态、实际绑定逻辑 CPU、ops/s 或失败原因",
)
async def get_job(job_id: str) -> JobOut:
    try:
        job = manager.get(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"作业不存在: {job_id}") from exc
    return manager.to_out(job, include_events=True)


@jobs_router.post(
    "/jobs/{job_id}/cancel",
    response_model=CancelResponse,
    summary="取消作业（排队 / 启动中 / 运行中均可）",
)
async def cancel_job(job_id: str) -> CancelResponse:
    try:
        job, accepted = manager.request_cancel(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"作业不存在: {job_id}") from exc
    message = (
        "取消已受理；将在安全检查点停止派发并终止子进程，回收后释放整核"
        if accepted
        else "作业已处于终态，无需取消"
    )
    logger.info("cancel job=%s accepted=%s state=%s", job_id, accepted, job.state)
    return CancelResponse(
        cancel_accepted=accepted,
        message=message,
        job=manager.to_out(job, include_events=True),
    )


@billing_router.post(
    "/billing/reconcile",
    response_model=BillingReconcileOut,
    summary="对账：核对账单与实际整核租约，给出补收/冲减行",
)
async def billing_reconcile(payload: BillingReconcileIn) -> BillingReconcileOut:
    """Reconcile a submitted bill against the scheduler's actual core leases.

    * Occupancy is counted from lease acquisition to lease release; startup and
      reclamation intervals count, a job that never acquired cores (queued or
      rejected) does not.
    * Only the part of each interval overlapping the requested UTC window is
      used; overlapping bill lines add their core counts together.
    * Comparison is piecewise (every segment between breakpoints), not just on
      total core-seconds.
    * An empty ``end`` reconciles up to the instant this snapshot was taken.
    * A window reaching outside what this process has observed cannot be
      reconciled and is reported as such.
    """
    observed_from_us, observed_to_us, segments = manager.lease_snapshot()
    window_start_us = dt_to_us(payload.start)
    if payload.end is None:
        window_end_us = observed_to_us
        requested_end = us_to_iso(observed_to_us)
    else:
        window_end_us = dt_to_us(payload.end)
        requested_end = us_to_iso(window_end_us)
    bill = [
        BillLine(
            job_id=line.job_id,
            numa_node=line.numa_node,
            start_us=dt_to_us(line.start),
            end_us=dt_to_us(line.end),
            cores=line.cores,
        )
        for line in payload.bill
    ]
    result = reconcile(
        window_start_us=window_start_us,
        window_end_us=window_end_us,
        observed_from_us=observed_from_us,
        observed_to_us=observed_to_us,
        actual_segments=segments,
        bill_lines=bill,
    )
    logger.info(
        "billing reconcile start=%s end=%s status=%s corrections=%d verification=%s",
        result["requested_start"], requested_end, result["status"],
        len(result["corrections"]),
        result["verification"]["ok"] if result["verification"] else "n/a",
    )
    return BillingReconcileOut(**result)


# Mount the same routers under both the canonical prefix and /api.
app.include_router(system_router)
app.include_router(system_router, prefix="/api")
app.include_router(jobs_router)
app.include_router(jobs_router, prefix="/api")
app.include_router(billing_router)
app.include_router(billing_router, prefix="/api")


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def index() -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>CPU 整核调度服务</title>
<style>
body{{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;max-width:860px;
margin:40px auto;padding:0 20px;color:#1f2937;line-height:1.6}}
h1{{border-bottom:3px solid #2563eb;padding-bottom:8px}}
code{{background:#f3f4f6;padding:2px 6px;border-radius:4px}}
a{{color:#2563eb}}
.card{{background:#f8fafc;border:1px solid #e5e7eb;border-radius:10px;padding:16px 20px;margin:16px 0}}
pre{{background:#0f172a;color:#e2e8f0;padding:14px;border-radius:8px;overflow-x:auto;font-size:13px}}
</style></head><body>
<h1>CPU 整核调度服务 <span style="font-size:14px;color:#6b7280">v{__version__}</span></h1>
<p>内置 CPU 基准（混合 xorshift + 浮点运算，按绑定的每个逻辑 CPU 计时聚合 ops/s）。
调度单位为同一 NUMA 节点上的空闲物理整核。</p>
<div class="card">
<b>交互式试跑：</b> <a href="/docs">/docs (Swagger UI)</a> &nbsp;|&nbsp;
<a href="/redoc">/redoc</a> &nbsp;|&nbsp;
<a href="/api/topology">GET /api/topology</a> &nbsp;|&nbsp;
<a href="/health">GET /health</a>
</div>
<div class="card"><b>快速开始（curl）</b>
<pre>curl -s -X POST http://localhost:8000/api/jobs \\
  -H 'Content-Type: application/json' \\
  -d '{{"duration_seconds": 3, "physical_cores": 2, "name": "demo"}}'

curl -s http://localhost:8000/api/jobs/&lt;job_id&gt;
curl -s -X POST http://localhost:8000/api/jobs/&lt;job_id&gt;/cancel</pre>
</div>
<p>状态机：<code>queued → starting → running → succeeded</code>，
异常路径为 <code>failed</code> / <code>cancelled</code>。</p>
</body></html>"""
    )


@app.exception_handler(404)
async def not_found_handler(request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": exc.detail})
