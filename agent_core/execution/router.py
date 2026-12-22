"""Resource-aware execution router selecting LocalSandboxBackend or ColabBackend."""

from __future__ import annotations

from .backends import ColabBackend, LocalSandboxBackend
from .interface import ExecutionRequest, ExecutionResult, ResourceRequirement, RoutingDecision
from .probe import ResourceProbe


class ExecutionRouter:
    """Routes light jobs locally and offloads heavy/GPU jobs to Colab."""

    def __init__(
        self,
        probe: ResourceProbe,
        local_backend: LocalSandboxBackend,
        colab_backend: ColabBackend,
        *,
        ram_headroom_mb: float = 256.0,
        disk_headroom_mb: float = 256.0,
    ) -> None:
        if ram_headroom_mb < 0:
            raise ValueError("ram_headroom_mb must be >= 0")
        if disk_headroom_mb < 0:
            raise ValueError("disk_headroom_mb must be >= 0")
        self._probe = probe
        self._local = local_backend
        self._colab = colab_backend
        self._ram_headroom_mb = float(ram_headroom_mb)
        self._disk_headroom_mb = float(disk_headroom_mb)

    def decide(self, requirements: ResourceRequirement) -> RoutingDecision:
        host = self._probe.sample()
        reasons: list[str] = []

        if requirements.min_cpu_cores > host.cpu_count:
            reasons.append(
                f"cpu shortage: requires {requirements.min_cpu_cores} core(s), "
                f"host has {host.cpu_count}"
            )

        required_ram = requirements.min_ram_mb + self._ram_headroom_mb
        if host.free_ram_mb is not None and host.free_ram_mb < required_ram:
            reasons.append(
                f"ram shortage: requires {requirements.min_ram_mb:.0f} MB "
                f"(+{self._ram_headroom_mb:.0f} MB headroom), "
                f"host has {host.free_ram_mb:.0f} MB free"
            )

        required_disk = requirements.min_disk_mb + self._disk_headroom_mb
        if host.free_disk_mb < required_disk:
            reasons.append(
                f"disk shortage: requires {requirements.min_disk_mb:.0f} MB "
                f"(+{self._disk_headroom_mb:.0f} MB headroom), "
                f"host has {host.free_disk_mb:.0f} MB free"
            )

        if requirements.requires_gpu:
            if not host.has_gpu:
                reasons.append("gpu required but no local GPU detected")
            elif (
                requirements.min_gpu_vram_mb > 0
                and host.gpu_vram_mb is not None
                and host.gpu_vram_mb < requirements.min_gpu_vram_mb
            ):
                reasons.append(
                    f"gpu vram shortage: requires {requirements.min_gpu_vram_mb:.0f} MB, "
                    f"host has {host.gpu_vram_mb:.0f} MB"
                )

        if reasons:
            return RoutingDecision(
                backend="colab",
                reasons=tuple(reasons),
                host_resources=host,
                requirements=requirements,
            )

        return RoutingDecision(
            backend="local",
            reasons=("host meets all CPU, RAM, disk, and GPU requirements",),
            host_resources=host,
            requirements=requirements,
        )

    def execute(self, request: ExecutionRequest) -> tuple[ExecutionResult, RoutingDecision]:
        decision = self.decide(request.requirements)
        backend = self._colab if decision.backend == "colab" else self._local
        return backend.execute(request), decision


__all__ = ["ExecutionRouter"]
