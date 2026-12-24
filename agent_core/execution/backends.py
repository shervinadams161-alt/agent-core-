"""Concrete local sandbox and ephemeral Google Colab execution backends."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .interface import BackendKind, ExecutionRequest, ExecutionResult, ExecutionStatus

DEFAULT_SAFE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "TERM",
        "PYTHONPATH",
    }
)

_SENSITIVE_KEY_MARKERS: tuple[str, ...] = (
    "API_KEY",
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "CREDENTIAL",
)

DispatchFn = Callable[[Path, ExecutionRequest], ExecutionResult]


def _safe_job_dir_name(job_id: str) -> str:
    """Turn ``job_id`` into one directory name; spaces survive, separators do not."""
    cleaned = re.sub(r"[^A-Za-z0-9._ -]+", "_", job_id.strip())
    return cleaned.strip("._ ") or "job"


def _truncate_bytes(data: bytes, max_bytes: int) -> tuple[str, bool]:
    if len(data) <= max_bytes:
        return data.decode("utf-8", errors="replace"), False
    return data[:max_bytes].decode("utf-8", errors="replace"), True


def _build_safe_env(request: ExecutionRequest, allow_extra_env: frozenset[str]) -> dict[str, str]:
    """Construct a minimal subprocess env without leaking secrets by default."""
    explicit_allowed = allow_extra_env | frozenset(request.allowed_env_keys)
    env: dict[str, str] = {}
    for key in DEFAULT_SAFE_ENV_KEYS:
        if key in os.environ:
            env[key] = os.environ[key]
    for key in explicit_allowed:
        if key in os.environ:
            env[key] = os.environ[key]
    for key, val in request.env.items():
        upper = key.upper()
        is_sensitive = any(marker in upper for marker in _SENSITIVE_KEY_MARKERS)
        if is_sensitive and key not in explicit_allowed:
            continue
        env[key] = val
    return env


class LocalSandboxBackend:
    """Runs bounded subprocess commands inside a dedicated workspace directory."""

    def __init__(
        self,
        workspace_root: str | Path,
        *,
        max_output_bytes: int = 65_536,
        allow_env_keys: tuple[str, ...] = (),
    ) -> None:
        self._workspace_root = Path(workspace_root).resolve()
        self._max_output_bytes = max(64, int(max_output_bytes))
        self._allow_env_keys = frozenset(allow_env_keys)

    @property
    def name(self) -> BackendKind:
        return "local"

    @property
    def workspace_root(self) -> Path:
        return self._workspace_root

    def execute(
        self, request: ExecutionRequest, *, working_dir: str | Path | None = None
    ) -> ExecutionResult:
        """Run ``request`` in its job directory, or in an existing ``working_dir``.

        ``working_dir`` is used exactly as named and must be inside the workspace root.
        """
        started = time.perf_counter()
        if working_dir is None:
            job_dir = self._workspace_root / _safe_job_dir_name(request.job_id)
            job_dir.mkdir(parents=True, exist_ok=True)
        else:
            job_dir = Path(working_dir).resolve()
            if not job_dir.is_relative_to(self._workspace_root):
                raise ValueError(f"working_dir escapes workspace root: {working_dir}")

        cmd = list(request.command)
        if request.script_content is not None:
            script_path = job_dir / Path(request.script_filename).name
            script_path.write_text(request.script_content, encoding="utf-8")
            if not cmd:
                cmd = ["python3", str(script_path)]

        if not cmd:
            return ExecutionResult(
                job_id=request.job_id,
                backend="local",
                status="failed",
                exit_code=None,
                stderr="ExecutionRequest requires either command or script_content",
                duration_ms=(time.perf_counter() - started) * 1000.0,
                message="empty command",
            )

        env = _build_safe_env(request, self._allow_env_keys)
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(job_dir),
                env=env,
                capture_output=True,
                timeout=request.timeout_seconds,
                check=False,
            )
            stdout, out_trunc = _truncate_bytes(proc.stdout or b"", self._max_output_bytes)
            stderr, err_trunc = _truncate_bytes(proc.stderr or b"", self._max_output_bytes)
            status: ExecutionStatus = "succeeded" if proc.returncode == 0 else "failed"
            return ExecutionResult(
                job_id=request.job_id,
                backend="local",
                status=status,
                exit_code=proc.returncode,
                stdout=stdout,
                stderr=stderr,
                duration_ms=(time.perf_counter() - started) * 1000.0,
                truncated=out_trunc or err_trunc,
                message="completed" if status == "succeeded" else f"exit code {proc.returncode}",
            )
        except subprocess.TimeoutExpired as exc:
            out_bytes = (
                exc.stdout if isinstance(exc.stdout, bytes) else (exc.stdout or "").encode("utf-8")
            )
            err_bytes = (
                exc.stderr if isinstance(exc.stderr, bytes) else (exc.stderr or "").encode("utf-8")
            )
            stdout, out_trunc = _truncate_bytes(out_bytes, self._max_output_bytes)
            stderr, err_trunc = _truncate_bytes(err_bytes, self._max_output_bytes)
            return ExecutionResult(
                job_id=request.job_id,
                backend="local",
                status="timed_out",
                exit_code=None,
                stdout=stdout,
                stderr=stderr,
                duration_ms=(time.perf_counter() - started) * 1000.0,
                truncated=out_trunc or err_trunc,
                message=f"timed out after {request.timeout_seconds}s",
            )
        except OSError as exc:
            return ExecutionResult(
                job_id=request.job_id,
                backend="local",
                status="failed",
                exit_code=None,
                stderr=str(exc),
                duration_ms=(time.perf_counter() - started) * 1000.0,
                message=f"os error: {exc}",
            )


class ColabBackend:
    """Packages heavy jobs as self-contained bundles for ephemeral Colab execution.

    When no live ``dispatch_fn`` is configured, returns an honest
    ``status="deferred"`` result pointing to the prepared bundle directory —
    it never fabricates execution results.
    """

    def __init__(
        self,
        bundles_root: str | Path,
        *,
        dispatch_fn: DispatchFn | None = None,
    ) -> None:
        self._bundles_root = Path(bundles_root).resolve()
        self._dispatch_fn = dispatch_fn

    @property
    def name(self) -> BackendKind:
        return "colab"

    @property
    def bundles_root(self) -> Path:
        return self._bundles_root

    def prepare_bundle(self, request: ExecutionRequest) -> Path:
        """Create a self-contained job bundle folder ready for Drive/Colab handoff."""
        bundle_dir = self._bundles_root / _safe_job_dir_name(request.job_id)
        bundle_dir.mkdir(parents=True, exist_ok=True)

        script_path_name: str | None = None
        if request.script_content is not None:
            script_path_name = Path(request.script_filename).name
            (bundle_dir / script_path_name).write_text(request.script_content, encoding="utf-8")

        manifest: dict[str, Any] = {
            "schema_version": 1,
            "created_at_utc": datetime.now(UTC).isoformat(),
            **request.to_manifest_dict(),
            "script_filename": script_path_name,
        }
        (bundle_dir / "job_manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return bundle_dir

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        started = time.perf_counter()
        bundle_dir = self.prepare_bundle(request)

        if self._dispatch_fn is not None:
            result = self._dispatch_fn(bundle_dir, request)
            return result

        return ExecutionResult(
            job_id=request.job_id,
            backend="colab",
            status="deferred",
            exit_code=None,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            bundle_path=str(bundle_dir),
            message=(
                "Colab job bundle created; no live Colab dispatcher is configured "
                "so execution is deferred."
            ),
            metadata={"manifest_path": str(bundle_dir / "job_manifest.json")},
        )


__all__ = [
    "DEFAULT_SAFE_ENV_KEYS",
    "ColabBackend",
    "DispatchFn",
    "LocalSandboxBackend",
]
