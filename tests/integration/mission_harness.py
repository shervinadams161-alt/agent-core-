"""Separate-process HTTP harness for Mission 5 tests.

Each ``Server`` runs ``python -m agent_core serve`` as a child process on its own
SQLite file, bound to loopback on an ephemeral port. ``kill`` sends SIGKILL, which is
a real crash: no shutdown hooks run. ``start`` on the same database simulates a
restart. Clients use only ``urllib`` against the real socket.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
API_TOKEN = "mission-test-api-token"
OPERATOR_KEY = "mission-test-operator-key"
SIGNING_SECRET = "mission-test-signing-secret-0123456789abcdef"


class Server:
    def __init__(
        self,
        db_path: Path,
        *,
        request_ttl: int = 3600,
        approval_ttl: int = 900,
        log_dir: Path | None = None,
        scheduler: bool = True,
    ) -> None:
        self.db_path = db_path
        self.request_ttl = request_ttl
        self.approval_ttl = approval_ttl
        # The server runs its MissionScheduler in the background by default, exactly as in
        # production. A test that asserts operator-driven semantics (a `run` call after a TTL)
        # must pass scheduler=False. Otherwise the background advance can win the race.
        self.scheduler = scheduler
        self.log_dir = log_dir or Path(tempfile.mkdtemp(prefix="mission-harness-"))
        self.proc: subprocess.Popen[bytes] | None = None
        self.base = ""

    def _env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_CORE_")}
        env.update(
            {
                "PYTHONPATH": str(REPO_ROOT),
                "AGENT_CORE_DB_PATH": str(self.db_path),
                "AGENT_CORE_API_HOST": "127.0.0.1",
                "AGENT_CORE_API_PORT": "0",
                "AGENT_CORE_API_TOKEN": API_TOKEN,
                "AGENT_CORE_OPERATOR_KEY": OPERATOR_KEY,
                "AGENT_CORE_TOKEN_SIGNING_SECRET": SIGNING_SECRET,
                "AGENT_CORE_MODEL_PROVIDER": "mock",
                "AGENT_CORE_MODEL": "mock-fast",
                "AGENT_CORE_ARTIFACT_ROOT": str(self.log_dir / "artifacts"),
                "AGENT_CORE_MISSION_REQUEST_TTL_SECONDS": str(self.request_ttl),
                "AGENT_CORE_APPROVAL_TTL_SECONDS": str(self.approval_ttl),
                "AGENT_CORE_MISSION_SCHEDULER_ENABLED": "true" if self.scheduler else "false",
                "AGENT_CORE_LOG_LEVEL": "ERROR",
            }
        )
        return env

    def start(self) -> None:
        assert self.proc is None or self.proc.poll() is not None, "server already running"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        # The child keeps this log open for its lifetime; the OS closes it on exit.
        stderr = open(self.log_dir / f"server-{os.getpid()}-{id(self)}.err", "wb")  # noqa: SIM115
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "agent_core", "serve"],
            cwd=str(REPO_ROOT),
            env=self._env(),
            stdout=subprocess.PIPE,
            stderr=stderr,
        )
        out = self.proc.stdout
        assert out is not None
        line: list[bytes] = []
        reader = threading.Thread(target=lambda: line.append(out.readline()), daemon=True)
        reader.start()
        reader.join(timeout=60)
        if not line or not line[0]:
            self.kill()
            raise RuntimeError("server did not report its port")
        announced = json.loads(line[0].decode())
        self.base = f"http://{announced['host']}:{announced['port']}"

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def kill(self) -> None:
        """SIGKILL: a real process crash. No cleanup code in the server runs."""
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=30)

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=30)

    # ---- HTTP client ----------------------------------------------------
    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        token: str | None = API_TOKEN,
        operator: bool = False,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{self.base}{path}", data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if token is not None:
            req.add_header("Authorization", f"Bearer {token}")
        if operator:
            req.add_header("X-Operator-Key", OPERATOR_KEY)
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as err:
            raw = err.read()
            try:
                payload = json.loads(raw) if raw else {}
            except ValueError:
                payload = {"raw": raw.decode(errors="replace")}
            return err.code, payload

    # ---- setup helpers ---------------------------------------------------
    def register_worker(self, name: str, capabilities: list[str]) -> str:
        status, body = self.call("POST", "/v1/agents", {"name": name, "capabilities": capabilities})
        assert status == 201, body
        return body["agent"]["id"]

    def worker_token(self, agent_id: str, scopes: list[str] | None = None) -> str:
        status, body = self.call(
            "POST",
            "/v1/tokens",
            {"agent_id": agent_id, "scopes": scopes or ["mission:work"], "ttl_seconds": 3600},
            operator=True,
        )
        assert status == 201, body
        return body["token"]


def new_server(
    tmp_path: Path,
    *,
    request_ttl: int = 3600,
    approval_ttl: int = 900,
    scheduler: bool = True,
) -> Server:
    return Server(
        tmp_path / "agent_core.db",
        request_ttl=request_ttl,
        approval_ttl=approval_ttl,
        log_dir=tmp_path / "logs",
        scheduler=scheduler,
    )


def wait_until(predicate: Callable[[], Any], *, what: str, timeout: float = 30.0) -> Any:
    """Poll ``predicate`` until it returns a truthy value, or fail after ``timeout`` seconds.

    This is a bounded condition wait, not a fixed sleep. A slow machine delays the
    condition, but it cannot make the test pass or fail early.
    """
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        time.sleep(0.05)
