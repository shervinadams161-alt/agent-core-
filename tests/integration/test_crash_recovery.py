"""Integration test: a process killed mid-step is recovered by the next one.

A real child process executes a two-step task and is killed with ``os._exit``
while the second step is running — no finalization, no cleanup.  A second
process then opens the same database and must be able to recover the task from
persisted state alone.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.models import AgentStatus, TaskStatus
from agent_core.runtime.worker import TaskWorker
from agent_core.tools.base import ToolContext, ToolResult, ToolSpec

REPO_ROOT = Path(__file__).resolve().parents[2]

_CHILD = r"""
import json
import os
import sys

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.tools.base import ToolResult, ToolSpec


class CrashTool:
    spec = ToolSpec(
        name="crash",
        description="kills the process on the second step",
        input_schema={
            "type": "object",
            "properties": {"label": {"type": "string"}},
            "additionalProperties": False,
        },
    )

    def execute(self, arguments, context):
        if arguments["label"] == "second":
            os._exit(9)
        return ToolResult.success({"label": arguments["label"]})


settings = Settings(db_path=sys.argv[1], api_token="t", log_level="ERROR")
container = build_container(settings, env={})
container.registry.register(CrashTool())
agent = container.agents.register(
    RegisterAgentRequest(name="crash-agent", allowed_tools=frozenset({"crash"}))
)
session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
task = container.tasks.create(
    agent_id=agent.id,
    session_id=session.id,
    title="crash",
    max_attempts=2,
    input={
        "steps": [
            {"id": "one", "tool": "crash", "arguments": {"label": "first"}},
            {"id": "two", "tool": "crash", "arguments": {"label": "second"}},
        ]
    },
)
container.tasks.enqueue(task.id)
print(json.dumps({"task_id": task.id, "agent_id": agent.id}), flush=True)
container.runtime.execute(task.id)
"""


def _settings(db_path: Path) -> Settings:
    return Settings(db_path=str(db_path), api_token="t", log_level="ERROR")


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return env


class _SurvivorTool:
    spec = ToolSpec(
        name="crash",
        description="the same tool, minus the crash",
        input_schema={
            "type": "object",
            "properties": {"label": {"type": "string"}},
            "additionalProperties": False,
        },
    )

    def execute(self, arguments, context: ToolContext) -> ToolResult:
        return ToolResult.success({"label": arguments["label"]})


def test_killed_executor_is_recovered_and_resumed(tmp_path: Path) -> None:
    db_path = tmp_path / "crash.db"
    child = subprocess.run(
        [sys.executable, "-c", _CHILD, str(db_path)],
        cwd=str(REPO_ROOT),
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert child.returncode == 9, child.stderr
    ids = json.loads(child.stdout.strip().splitlines()[-1])
    task_id, agent_id = ids["task_id"], ids["agent_id"]

    container = build_container(_settings(db_path), env={})
    try:
        # --- what the dead process left behind ------------------------------
        orphan = container.tasks.get(task_id)
        assert orphan.status is TaskStatus.RUNNING
        assert orphan.attempt == 1
        assert container.agents.get(agent_id).status is AgentStatus.BUSY
        assert [s.status.value for s in container.steps.list(task_id)] == ["succeeded", "running"]
        assert [(a.attempt, a.status) for a in container.tasks.attempts(task_id)] == [
            (1, "running")
        ]

        # --- the next process recovers it -----------------------------------
        worker = TaskWorker(
            queue=container.queue,  # type: ignore[arg-type]
            tasks=container.tasks,
            runtime=container.runtime,
            clock=container.clock,
            logger=container.logger,
            recover_on_start=True,
        )
        assert worker.recover() == 1
        recovered = container.tasks.get(task_id)
        assert recovered.status is TaskStatus.RETRY_SCHEDULED
        assert recovered.error is not None
        assert recovered.error["code"] == "interrupted"
        assert container.agents.get(agent_id).status is AgentStatus.READY
        assert [s.status.value for s in container.steps.list(task_id)] == ["succeeded", "pending"]
        assert [(a.attempt, a.status) for a in container.tasks.attempts(task_id)] == [
            (1, "interrupted")
        ]

        # --- and can finish it without replaying the completed step ---------
        container.registry.register(_SurvivorTool())
        container.tasks.retry(task_id)
        report = container.runtime.execute(task_id)
        assert report.task.status is TaskStatus.SUCCEEDED
        assert report.task.attempt == 2
        assert [e["arguments"] for e in report.tool_executions] == [{"label": "second"}]
        assert report.task.result == {
            "steps_executed": 2,
            "outputs": [{"label": "first"}, {"label": "second"}],
        }
        assert [(a.attempt, a.status) for a in container.tasks.attempts(task_id)] == [
            (1, "interrupted"),
            (2, "succeeded"),
        ]
    finally:
        container.close()


def test_cli_worker_once_recovers_a_killed_executor(tmp_path: Path) -> None:
    db_path = tmp_path / "crash_cli.db"
    child = subprocess.run(
        [sys.executable, "-c", _CHILD, str(db_path)],
        cwd=str(REPO_ROOT),
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert child.returncode == 9, child.stderr
    task_id = json.loads(child.stdout.strip().splitlines()[-1])["task_id"]

    worker = subprocess.run(
        [sys.executable, "-m", "agent_core", "worker", "--db", str(db_path), "--once"],
        cwd=str(REPO_ROOT),
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert worker.returncode == 0, worker.stderr
    payload = json.loads(worker.stdout.strip().splitlines()[-1])
    assert payload["recovered"] == 1
    # the retry is scheduled with a backoff, so this cycle has nothing to run
    assert payload["report"]["executed"] == 0

    container = build_container(_settings(db_path), env={})
    try:
        assert container.tasks.get(task_id).status is TaskStatus.RETRY_SCHEDULED
    finally:
        container.close()
