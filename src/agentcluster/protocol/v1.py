"""Node inventory, heartbeat, and job wire contracts for protocol v1."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    UUID4,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

type Text = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)
]
type Count = Annotated[int, Field(ge=0)]
type Capacity = Annotated[int, Field(gt=0)]
type WorkspaceHold = Annotated[int, Field(ge=0, le=60)]
type Percent = Annotated[float, Field(ge=0, le=100)]
type CommitId = Annotated[str, Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")]


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", allow_inf_nan=False, frozen=True
    )


class _Document(_Record):
    protocol_version: Literal["1"]


class NodeIdentity(_Document):
    node_id: UUID4
    hostname: Text
    os: Text
    architecture: Text
    agent_version: Text


class GPUDevice(_Record):
    device_id: Text
    vendor: Text | None = None
    model: Text | None = None
    vram_total_bytes: Capacity | None = None
    driver_version: Text | None = None
    compute_ready: bool | None = None


class HardwareInventory(_Document):
    cpu_model: Text | None = None
    physical_cores: Capacity | None = None
    logical_cores: Capacity | None = None
    memory_total_bytes: Capacity | None = None
    workspace_total_bytes: Capacity | None = None
    gpu_probe: Literal["ok", "not_probed", "unsupported", "permission_denied", "error"]
    gpus: tuple[GPUDevice, ...] | None = None

    @model_validator(mode="after")
    def validate_gpu_inventory(self) -> Self:
        if (self.gpu_probe == "ok") != (self.gpus is not None):
            raise ValueError(
                "a successful GPU probe requires a list; other outcomes require null"
            )
        if self.gpus and len({gpu.device_id for gpu in self.gpus}) != len(self.gpus):
            raise ValueError("GPU device IDs must be unique within a node")
        return self


class RuntimeCapability(_Document):
    name: Text
    presence: Literal["present", "absent", "unknown"]
    version: Text | None = None

    @model_validator(mode="after")
    def validate_version(self) -> Self:
        if self.version is not None and self.presence != "present":
            raise ValueError("a runtime version requires a present runtime")
        return self


class GPUSample(_Record):
    device_id: Text
    utilization_percent: Percent | None = None
    vram_available_bytes: Count | None = None


class ResourceSnapshot(_Document):
    sampled_at: AwareDatetime
    cpu_utilization_percent: Percent | None = None
    memory_available_bytes: Count | None = None
    workspace_available_bytes: Count | None = None
    gpu_samples: tuple[GPUSample, ...] | None = None
    running_jobs: Count | None = None
    available_slots: Count | None = None

    @model_validator(mode="after")
    def validate_gpu_samples(self) -> Self:
        samples = self.gpu_samples or ()
        if len({gpu.device_id for gpu in samples}) != len(samples):
            raise ValueError("GPU device IDs must be unique within a sample")
        return self


class Heartbeat(_Document):
    node_id: UUID4
    ready: bool | None = None
    snapshot: ResourceSnapshot


class Registration(_Document):
    identity: NodeIdentity
    hardware: HardwareInventory
    runtimes: tuple[RuntimeCapability, ...]
    snapshot: ResourceSnapshot


class WorkspaceResult(_Document):
    attempt: UUID4
    available_bytes: Count | None


class WorkspaceRequest(_Document):
    node_id: UUID4
    hold_seconds: WorkspaceHold = Field(default=0, exclude_if=lambda value: value == 0)


class WorkspaceClaim(_Record):
    id: UUID
    attempt: UUID4
    hold_seconds: WorkspaceHold = 0


class DiffReviewInput(_Record):
    base_commit: CommitId
    head_commit: CommitId
    acceptance_criteria: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1)
    ]
    api_contract: str
    diff: Annotated[str, Field(min_length=1)]


class ReviewRequest(_Document):
    source: Annotated[str, Field(min_length=1, max_length=65536)]
    effort: Literal["low", "medium", "high"] = "medium"
    structured: Literal[True] | None = None

    @model_validator(mode="after")
    def validate_source(self) -> Self:
        if len(self.source.encode()) > 65536 or "\x00" in self.source:
            raise ValueError("expected up to 64 KiB of UTF-8 text without null bytes")
        if self.structured:
            DiffReviewInput.model_validate_json(self.source)
        return self


class ReviewFinding(_Record):
    severity: Literal["critical", "high", "medium", "low"]
    path: Text
    side: Literal["base", "head"]
    line: Capacity
    evidence: Annotated[str, Field(min_length=1, max_length=1000)]


class ReviewReport(_Record):
    summary: Annotated[str, Field(min_length=1, max_length=1000)]
    findings: Annotated[list[ReviewFinding], Field(max_length=32)]
    limitations: Annotated[list[Text], Field(max_length=16)]


class TokenUsage(_Record):
    input_tokens: Count | None = None
    output_tokens: Count | None = None
    cache_creation_input_tokens: Count | None = None
    cache_read_input_tokens: Count | None = None


class JobResult(_Document):
    attempt: UUID4
    output: (
        Annotated[str, Field(min_length=1, max_length=65536, pattern=r"^[^\x00]+$")]
        | None
    )
    failure_reason: Literal["provider_error", "timeout", "quota_limit"] | None = None
    retry_at: AwareDatetime | None = None
    usage: TokenUsage | None = None

    @model_validator(mode="after")
    def validate_result(self) -> Self:
        if self.output is not None and self.failure_reason is not None:
            raise ValueError("a successful result cannot also carry a failure reason")
        if (self.retry_at is not None) != (self.failure_reason == "quota_limit"):
            raise ValueError("retry time is required only for a quota-limited result")
        return self


ReviewResult = JobResult


class ComposeRequest(_Document):
    repository: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
    commit: CommitId


class InferenceRequest(_Document):
    model: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
    prompt: Annotated[str, Field(min_length=1, max_length=4096, pattern=r"^[^\x00]+$")]
    max_tokens: Annotated[int, Field(ge=1, le=256)] = 96


class JobClaim[T: BaseModel, K: str](_Document):
    id: UUID
    attempt: UUID4
    kind: K
    lease_until: AwareDatetime
    request: T


class ReviewClaim(JobClaim[ReviewRequest, Literal["review"]]):
    pass


class ComposeClaim(JobClaim[ComposeRequest, Literal["compose"]]):
    pass


class InferenceClaim(JobClaim[InferenceRequest, Literal["inference"]]):
    pass
