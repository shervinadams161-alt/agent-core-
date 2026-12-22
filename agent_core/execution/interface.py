"""Core contracts and frozen dataclasses for pluggable execution backends."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, Protocol, runtime_checkable

BackendKind = Literal["local", "colab"]
ExecutionStatus = Literal["succeeded", "failed", "timed_out", "deferred"]


@dataclass(frozen=True, slots=True)
class ResourceRequirement:
    """Minimum host resources required to run a job locally."""

    min_cpu_cores: float = 1.0
    min_ram_mb: float = 256.0
    min_disk_mb: float = 128.0
    requires_gpu: bool = False
    min_gpu_vram_mb: float = 0.0

    def __post_init__(self) -> None:
        if self.min_cpu_cores < 0:
            raise ValueError("min_cpu_cores must be >= 0")
        if self.min_ram_mb < 0:
            raise ValueError("min_ram_mb must be >= 0")
        if self.min_disk_mb < 0:
            raise ValueError("min_disk_mb must be >= 0")
        if self.min_gpu_vram_mb < 0:
            raise ValueError("min_gpu_vram_mb must be >= 0")

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_cpu_cores": self.min_cpu_cores,
            "min_ram_mb": self.min_ram_mb,
            "min_disk_mb": self.min_disk_mb,
            "requires_gpu": self.requires_gpu,
            "min_gpu_vram_mb": self.min_gpu_vram_mb,
        }


@dataclass(frozen=True, slots=True)
class HostResources:
    """Observed host compute and storage capacity."""

    cpu_count: int
    total_ram_mb: float | None
    free_ram_mb: float | None
    free_disk_mb: float
    total_disk_mb: float
    has_gpu: bool = False
    gpu_name: str | None = None
    gpu_vram_mb: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "cpu_count": self.cpu_count,
            "total_ram_mb": self.total_ram_mb,
            "free_ram_mb": self.free_ram_mb,
            "free_disk_mb": round(self.free_disk_mb, 2),
            "total_disk_mb": round(self.total_disk_mb, 2),
            "has_gpu": self.has_gpu,
            "gpu_name": self.gpu_name,
            "gpu_vram_mb": self.gpu_vram_mb,
        }


@dataclass(frozen=True, slots=True)
class ExecutionRequest:
    """Immutable description of one command or heavy compute job."""

    job_id: str
    command: tuple[str, ...] = ()
    script_content: str | None = None
    script_filename: str = "job.py"
    requirements: ResourceRequirement = field(default_factory=ResourceRequirement)
    timeout_seconds: float = 30.0
    env: Mapping[str, str] = field(default_factory=dict)
    allowed_env_keys: tuple[str, ...] = ()
    artifacts: tuple[Mapping[str, Any], ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.job_id or not self.job_id.strip():
            raise ValueError("job_id must be non-empty")
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be > 0")
        object.__setattr__(self, "job_id", self.job_id.strip())
        object.__setattr__(self, "command", tuple(str(x) for x in self.command))
        object.__setattr__(
            self, "env", MappingProxyType({str(k): str(v) for k, v in self.env.items()})
        )
        object.__setattr__(self, "allowed_env_keys", tuple(str(k) for k in self.allowed_env_keys))
        object.__setattr__(
            self,
            "artifacts",
            tuple(MappingProxyType(dict(a)) for a in self.artifacts),
        )
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_manifest_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "command": list(self.command),
            "script_filename": self.script_filename if self.script_content is not None else None,
            "requirements": self.requirements.to_dict(),
            "timeout_seconds": self.timeout_seconds,
            "artifacts": [dict(a) for a in self.artifacts],
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    """Structured outcome returned by any ExecutionBackend."""

    job_id: str
    backend: BackendKind
    status: ExecutionStatus
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    duration_ms: float = 0.0
    truncated: bool = False
    bundle_path: str | None = None
    message: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def ok(self) -> bool:
        return self.status == "succeeded"

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "backend": self.backend,
            "status": self.status,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "duration_ms": round(self.duration_ms, 2),
            "truncated": self.truncated,
            "bundle_path": self.bundle_path,
            "message": self.message,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True, slots=True)
class RoutingDecision:
    """Explains why ExecutionRouter selected local or Colab execution."""

    backend: BackendKind
    reasons: tuple[str, ...]
    host_resources: HostResources
    requirements: ResourceRequirement

    def __post_init__(self) -> None:
        object.__setattr__(self, "reasons", tuple(str(r) for r in self.reasons))

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "reasons": list(self.reasons),
            "host_resources": self.host_resources.to_dict(),
            "requirements": self.requirements.to_dict(),
        }


@runtime_checkable
class ExecutionBackend(Protocol):
    """Protocol implemented by local sandbox and remote Colab backends."""

    @property
    def name(self) -> BackendKind: ...

    def execute(self, request: ExecutionRequest) -> ExecutionResult: ...


__all__ = [
    "BackendKind",
    "ExecutionBackend",
    "ExecutionRequest",
    "ExecutionResult",
    "ExecutionStatus",
    "HostResources",
    "ResourceRequirement",
    "RoutingDecision",
]
