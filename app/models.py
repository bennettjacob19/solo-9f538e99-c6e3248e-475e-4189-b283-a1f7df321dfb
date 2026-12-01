"""Request / response schemas for the scheduling API."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

from .config import settings

JobState = Literal["queued", "starting", "running", "succeeded", "cancelled", "failed"]
TERMINAL_STATES = ("succeeded", "cancelled", "failed")


class JobCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    duration_seconds: float = Field(
        ...,
        gt=0,
        le=settings.max_duration_seconds,
        examples=[2.0],
        validation_alias=AliasChoices(
            "duration_seconds", "duration", "seconds", "run_seconds"
        ),
        description=(
            "内置 CPU 基准的运行秒数（按墙钟时间计，每个被绑逻辑 CPU 各跑这么久）。"
            f"允许范围 {settings.min_duration_seconds}..{settings.max_duration_seconds} 秒。"
            "兼容别名：duration / seconds / run_seconds。"
        ),
    )
    physical_cores: int = Field(
        ...,
        ge=settings.min_physical_cores,
        le=settings.max_physical_cores,
        examples=[2],
        validation_alias=AliasChoices(
            "physical_cores", "cores", "core_count", "num_cores"
        ),
        description=(
            "需要独占的物理核数；调度器只会在同一个 NUMA 节点上分配完整物理核"
            "（该核的全部在线逻辑 CPU 都必须在服务进程亲和掩码内）。"
            "兼容别名：cores / core_count / num_cores。"
        ),
    )
    name: str | None = Field(
        default=None,
        max_length=128,
        examples=["smoke-test"],
        validation_alias=AliasChoices("name", "label"),
        description="可选的作业备注名（兼容别名 label）。",
    )


class AllocatedCore(BaseModel):
    numa_node: int
    package_id: int
    core_id: int
    logical_cpus: list[int]


class JobEvent(BaseModel):
    ts: float
    event: str
    detail: dict = Field(default_factory=dict)


class JobOut(BaseModel):
    id: str = Field(description="作业 ID，用于查询 / 取消")
    name: str | None = None
    duration_seconds: float
    physical_cores: int
    state: JobState
    cancel_requested: bool = False
    numa_node: int | None = Field(default=None, description="实际分配所在的 NUMA 节点")
    allocated_cores: list[AllocatedCore] = Field(default_factory=list)
    bound_cpus: list[int] = Field(
        default_factory=list,
        description="基准子进程实际绑定的逻辑 CPU 列表（所分配整核的全部兄弟线程）",
    )
    pid: int | None = Field(default=None, description="基准子进程 PID")
    ops_per_second: float | None = Field(default=None, description="聚合每秒完成运算次数")
    total_operations: int | None = None
    elapsed_seconds: float | None = None
    failure_reason: str | None = Field(default=None, description="失败 / 拒绝派工原因")
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    lease_acquired_at: str | None = Field(
        default=None,
        description="整核租约开始时刻（UTC，含启动/绑核/开闸阶段；排队未领核为空）",
    )
    lease_released_at: str | None = Field(
        default=None,
        description="整核租约归还时刻（UTC，子进程回收之后）；仍占用则为空",
    )
    events: list[JobEvent] = Field(default_factory=list)


class CancelResponse(BaseModel):
    cancel_accepted: bool
    message: str
    job: JobOut


class TopologyCore(BaseModel):
    numa_node: int
    package_id: int
    core_id: int
    logical_cpus: list[int]


class TopologyNode(BaseModel):
    numa_node: int
    physical_cores: int
    eligible_whole_cores: int
    free_whole_cores: int
    cores: list[TopologyCore]


class IneligibleCore(BaseModel):
    numa_node: int
    package_id: int
    core_id: int
    logical_cpus: list[int]
    reason: str


class TopologyOut(BaseModel):
    online_cpus: list[int]
    service_affinity_cpus: list[int]
    eligible_whole_core_total: int
    nodes: list[TopologyNode]
    ineligible_cores: list[IneligibleCore]


class HealthOut(BaseModel):
    status: str
    service: str
    version: str
    time: str
    active_jobs: int
    queued_jobs: int
    eligible_whole_cores: int


class BillingLineIn(BaseModel):
    """One billed line: job id, NUMA node, UTC interval and signed core count."""

    model_config = ConfigDict(populate_by_name=True)

    job_id: str = Field(
        ...,
        min_length=1,
        max_length=128,
        validation_alias=AliasChoices("job_id", "job", "jobId"),
        description="作业号",
        examples=["7d6add9333de"],
    )
    numa_node: int = Field(
        ...,
        ge=0,
        validation_alias=AliasChoices("numa_node", "node", "numaNode"),
        description="NUMA 节点编号",
        examples=[0],
    )
    start: datetime = Field(
        ...,
        validation_alias=AliasChoices("start", "start_time", "startTime", "from"),
        description="UTC 占用开始时间（ISO 8601；无时区按 UTC 解释）",
        examples=["2026-12-01T16:16:31.000000+00:00"],
    )
    end: datetime = Field(
        ...,
        validation_alias=AliasChoices("end", "end_time", "endTime", "to"),
        description="UTC 占用结束时间（ISO 8601；无时区按 UTC 解释）",
        examples=["2026-12-01T16:16:33.000000+00:00"],
    )
    cores: int = Field(
        ...,
        validation_alias=AliasChoices("cores", "physical_cores", "core_count",
                                      "coreCount"),
        description="带正负号的整核数；负数表示冲减（账单上其他行仍为正）",
        examples=[2],
    )

    @model_validator(mode="after")
    def _check_interval(self) -> "BillingLineIn":
        if self.end <= self.start:
            raise ValueError("账单行结束时间必须晚于开始时间")
        return self


class BillingReconcileIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    start: datetime = Field(
        ...,
        validation_alias=AliasChoices("start", "window_start", "period_start",
                                      "start_time"),
        description="对账时段 UTC 起（ISO 8601；无时区按 UTC 解释）",
        examples=["2026-12-01T16:16:31+00:00"],
    )
    end: datetime | None = Field(
        default=None,
        validation_alias=AliasChoices("end", "window_end", "period_end",
                                      "end_time"),
        description="对账时段 UTC 止；留空表示结到本次取数时刻",
        examples=["2026-12-01T16:20:00+00:00"],
    )
    bill: list[BillingLineIn] = Field(
        default_factory=list,
        description="账单行：每行含作业号、NUMA 节点、UTC 占用起止与带正负号的整核数。"
                    "重叠行的核数相加。",
    )

    @model_validator(mode="after")
    def _check_window(self) -> "BillingReconcileIn":
        if self.end is not None and self.end <= self.start:
            raise ValueError("对账结束时间必须晚于开始时间")
        return self


class ReconcileLineOut(BaseModel):
    job_id: str
    numa_node: int
    start: str
    end: str
    cores: int


class CorrectionLineOut(ReconcileLineOut):
    kind: Literal["补收", "冲减"]
    core_seconds: float


class ActualSegmentOut(ReconcileLineOut):
    state: str
    released: bool
    open_ended: bool


class ReconcileTotals(BaseModel):
    bill_core_seconds: float = Field(description="账单在窗口内的核秒合计")
    actual_core_seconds: float = Field(description="实际租约在窗口内的核秒合计")
    delta_core_seconds: float = Field(description="实际 − 账单（补收为正）")
    correction_core_seconds: float = Field(description="补正行合计核秒")


class ReconcileVerification(BaseModel):
    ok: bool = Field(description="把补正行并入原账后，同一时段逐段复核是否无差异")
    merged_bill_line_count: int
    residual_segments: list[ReconcileLineOut]
    residual_core_seconds: float


class BillingReconcileOut(BaseModel):
    status: Literal["ok", "cannot_reconcile"]
    reason: str | None = None
    requested_start: str
    requested_end: str
    reconciled_start: str | None = Field(description="实际核对的时段起点（UTC）")
    reconciled_end: str | None = Field(description="实际核对的时段终点（UTC）")
    observed_from: str = Field(description="本服务已观测租约的最早时刻")
    observed_to: str = Field(description="本次取数时刻（快照时刻）")
    window_seconds: float | None = None
    bill_lines: list[ReconcileLineOut]
    actual_segments: list[ActualSegmentOut]
    corrections: list[CorrectionLineOut]
    totals: ReconcileTotals | None = None
    verification: ReconcileVerification | None = None
