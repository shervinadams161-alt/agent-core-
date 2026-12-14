"""Execution adapter interfaces and a restricted local integration-test adapter."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Protocol

from .registry import ToolSpec


@dataclass(frozen=True)
class RuntimeResult:
    status: str
    output: Any = None


class RuntimeAdapter(Protocol):
    # These declarations come from the trusted adapter, never from a tool manifest.
    isolated: bool
    supported_resources: frozenset[str]
    def healthy(self) -> bool: ...
    def run(self, spec: ToolSpec, payload: bytes, *, timeout: float, cancel: threading.Event,
            max_output_bytes: int, max_memory_bytes: int | None, max_cpu_seconds: int | None) -> RuntimeResult: ...


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj: raise ValueError('duplicate JSON key')
        obj[key] = value
    return obj


class LocalProcessAdapter:
    """Fixed host-configured commands for tests. NOT a security sandbox."""
    isolated = False
    supported_resources = frozenset({'wall_time', 'input_bytes', 'output_bytes'})

    def __init__(self, commands: Mapping[tuple[str, str], tuple[str, ...]], *, allow_unsafe_local: bool = False):
        if allow_unsafe_local is not True: raise ValueError('local subprocesses are not sandboxed; explicit opt-in required')
        self._commands = dict(commands)
        for key, cmd in self._commands.items():
            if not isinstance(key, tuple) or len(key) != 2 or not isinstance(cmd, tuple) or not cmd or not all(isinstance(x, str) for x in cmd) or not os.path.isabs(cmd[0]):
                raise ValueError('commands must be fixed argv tuples with absolute executables')

    def healthy(self) -> bool:
        return bool(self._commands) and all(os.path.isfile(c[0]) and os.access(c[0], os.X_OK) for c in self._commands.values())

    def run(self, spec: ToolSpec, payload: bytes, *, timeout: float, cancel: threading.Event,
            max_output_bytes: int, max_memory_bytes: int | None, max_cpu_seconds: int | None) -> RuntimeResult:
        if max_memory_bytes is not None or max_cpu_seconds is not None: return RuntimeResult('unavailable')
        command = self._commands.get((spec.name, spec.version))
        if command is None or not self.healthy(): return RuntimeResult('unavailable')
        if cancel.is_set(): return RuntimeResult('cancelled')
        with tempfile.TemporaryDirectory(prefix='agent-tool-') as directory:
            inp = Path(directory) / 'stdin'; out = Path(directory) / 'stdout'; err = Path(directory) / 'stderr'
            inp.write_bytes(payload)
            try:
                with inp.open('rb') as stdin, out.open('wb') as stdout, err.open('wb') as stderr:
                    process = subprocess.Popen(command, stdin=stdin, stdout=stdout, stderr=stderr, cwd=directory,
                                               env={}, start_new_session=True, close_fds=True)
                    deadline = time.monotonic() + timeout
                    status = None
                    while process.poll() is None:
                        if cancel.is_set(): status = 'cancelled'; break
                        if time.monotonic() >= deadline: status = 'timeout'; break
                        if out.stat().st_size > max_output_bytes or err.stat().st_size > max_output_bytes: status = 'resource_limit'; break
                        cancel.wait(min(0.01, max(0, deadline - time.monotonic())))
                    if status:
                        if os.name == 'posix':
                            try: os.killpg(process.pid, signal.SIGKILL)
                            except ProcessLookupError: pass
                        else: process.kill()
                        process.wait()
                        return RuntimeResult(status)
                    if process.returncode != 0: return RuntimeResult('tool_failure')
                if out.stat().st_size > max_output_bytes or err.stat().st_size > max_output_bytes: return RuntimeResult('resource_limit')
                try:
                    output = json.loads(out.read_bytes(), object_pairs_hook=_unique_object,
                                        parse_constant=lambda _: (_ for _ in ()).throw(ValueError('nonfinite')))
                except (ValueError, UnicodeError, RecursionError): return RuntimeResult('invalid_output')
                return RuntimeResult('ok', output)
            except (OSError, subprocess.SubprocessError):
                return RuntimeResult('runtime_failure')
