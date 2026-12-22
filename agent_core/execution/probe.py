"""Stdlib-only host resource probe for CPU, RAM, disk, and optional GPU."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

from .interface import HostResources

ProbeFn = Callable[[], HostResources]


def parse_proc_meminfo(content: str) -> tuple[float | None, float | None]:
    """Parse ``MemTotal`` and ``MemAvailable`` (or ``MemFree``) from ``/proc/meminfo`` in MB."""
    values_kb: dict[str, float] = {}
    for line in content.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(":"):
            key = parts[0][:-1]
            try:
                values_kb[key] = float(parts[1])
            except ValueError:
                continue
    total_kb = values_kb.get("MemTotal")
    free_kb = values_kb.get("MemAvailable", values_kb.get("MemFree"))
    total_mb = (total_kb / 1024.0) if total_kb is not None else None
    free_mb = (free_kb / 1024.0) if free_kb is not None else None
    return total_mb, free_mb


def _probe_linux_memory(
    meminfo_path: Path = Path("/proc/meminfo"),
) -> tuple[float | None, float | None]:
    try:
        if meminfo_path.exists():
            return parse_proc_meminfo(meminfo_path.read_text(encoding="utf-8", errors="ignore"))
    except OSError:
        pass
    return None, None


def _probe_nvidia_gpu(timeout_seconds: float = 1.5) -> tuple[bool, str | None, float | None]:
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return False, None, None
    try:
        proc = subprocess.run(
            [
                nvidia_smi,
                "--query-gpu=name,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return False, None, None
        first_line = proc.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in first_line.split(",")]
        name = parts[0] if parts else None
        vram_mb: float | None = None
        if len(parts) >= 2:
            try:
                vram_mb = float(parts[1])
            except ValueError:
                vram_mb = None
        return True, name, vram_mb
    except (OSError, subprocess.TimeoutExpired):
        return False, None, None


class ResourceProbe:
    """Inspects host CPU, RAM, disk space, and optional NVIDIA GPU availability."""

    def __init__(
        self,
        disk_path: str | Path = ".",
        *,
        check_gpu: bool = True,
        gpu_timeout_seconds: float = 1.5,
        probe_fn: ProbeFn | None = None,
    ) -> None:
        self._disk_path = Path(disk_path)
        self._check_gpu = check_gpu
        self._gpu_timeout_seconds = max(0.2, float(gpu_timeout_seconds))
        self._probe_fn = probe_fn

    def sample(self) -> HostResources:
        """Return a snapshot of current host resources."""
        if self._probe_fn is not None:
            return self._probe_fn()

        cpu_count = os.cpu_count() or 1
        total_ram_mb, free_ram_mb = _probe_linux_memory()

        target = self._disk_path if self._disk_path.exists() else Path.cwd()
        usage = shutil.disk_usage(target)
        total_disk_mb = usage.total / (1024.0 * 1024.0)
        free_disk_mb = usage.free / (1024.0 * 1024.0)

        has_gpu, gpu_name, gpu_vram_mb = (False, None, None)
        if self._check_gpu:
            has_gpu, gpu_name, gpu_vram_mb = _probe_nvidia_gpu(self._gpu_timeout_seconds)

        return HostResources(
            cpu_count=cpu_count,
            total_ram_mb=total_ram_mb,
            free_ram_mb=free_ram_mb,
            free_disk_mb=free_disk_mb,
            total_disk_mb=total_disk_mb,
            has_gpu=has_gpu,
            gpu_name=gpu_name,
            gpu_vram_mb=gpu_vram_mb,
        )


__all__ = ["ProbeFn", "ResourceProbe", "parse_proc_meminfo"]
