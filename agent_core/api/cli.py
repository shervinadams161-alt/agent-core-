"""CLI entry points: ``serve``, ``worker`` and ``demo``.

``serve``  runs the HTTP API (and the embedded worker when
``AGENT_CORE_WORKER_ENABLED`` is set).
``worker`` runs the background task worker as the sole executor for a
database; it recovers tasks orphaned by a terminated executor on start.
``demo``   runs the vertical slice end-to-end and prints a JSON report.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading

from .. import __version__
from ..bootstrap import build_container
from ..config import Settings
from ..errors import AgentCoreError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-core", description="SELF Agent Core runtime")
    parser.add_argument("--version", action="version", version=f"agent-core {__version__}")
    sub = parser.add_subparsers(dest="command")

    serve_p = sub.add_parser("serve", help="run the HTTP API")
    serve_p.add_argument("--host", default=None)
    serve_p.add_argument("--port", type=int, default=None)
    serve_p.add_argument("--db", default=None)

    demo_p = sub.add_parser("demo", help="run the vertical slice end-to-end and print JSON")
    demo_p.add_argument("--db", default=None)

    worker_p = sub.add_parser("worker", help="run the background task worker")
    worker_p.add_argument("--db", default=None)
    worker_p.add_argument("--poll-interval", type=float, default=None)
    worker_p.add_argument("--batch-size", type=int, default=None)
    worker_p.add_argument(
        "--once", action="store_true", help="run a single dispatch cycle and exit"
    )
    worker_p.add_argument(
        "--no-recover",
        action="store_true",
        help="do not recover tasks left running by a terminated executor",
    )

    args = parser.parse_args(argv)
    if args.command == "serve":
        return _serve(args)
    if args.command == "worker":
        return _worker(args)
    if args.command == "demo":
        return _demo(args)
    parser.print_help()
    return 2


def _settings_from_args(args: argparse.Namespace) -> Settings:
    settings = Settings.from_env()
    changes: dict[str, object] = {}
    if getattr(args, "host", None) is not None:
        changes["api_host"] = args.host
    if getattr(args, "port", None) is not None:
        changes["api_port"] = args.port
    if getattr(args, "db", None) is not None:
        changes["db_path"] = args.db
    return settings.with_overrides(**changes) if changes else settings


def _serve(args: argparse.Namespace) -> int:
    from ..bootstrap import build_container as build
    from .server import create_server

    settings = _settings_from_args(args)
    try:
        settings.validate_for_bind()
    except AgentCoreError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return 2
    container = build(settings)
    server = create_server(container)
    host, port = server.address
    if settings.worker_enabled and container.worker is not None:
        container.worker.start()
    if settings.mission_scheduler_enabled and container.mission_scheduler is not None:
        container.mission_scheduler.start()
    print(
        json.dumps(
            {
                "event": "server.starting",
                "host": host,
                "port": port,
                "db": settings.db_path,
                "auth_enforced": bool(settings.api_token),
                "operator_actions_enabled": bool(settings.operator_key),
                "worker_enabled": bool(settings.worker_enabled),
                "mission_scheduler_enabled": bool(settings.mission_scheduler_enabled),
            }
        ),
        flush=True,
    )

    def _request_stop(signum: int, _frame: object) -> None:
        # Runs inside serve_forever, so shutdown() must be called from another thread or it
        # would wait on itself. serve_forever then returns and the finally block below runs.
        print(json.dumps({"event": "server.stopping", "signal": signum}), flush=True)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _request_stop)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print(json.dumps({"event": "server.stopping"}), flush=True)
    finally:
        if container.mission_scheduler is not None:
            container.mission_scheduler.stop()
        if container.worker is not None:
            container.worker.stop()
        server.shutdown()
        container.close()
    return 0


def _worker(args: argparse.Namespace) -> int:
    """Run the dispatch loop as the sole executor for the database."""
    from ..runtime.worker import TaskWorker

    settings = _settings_from_args(args)
    changes: dict[str, object] = {}
    if getattr(args, "poll_interval", None) is not None:
        changes["worker_poll_interval_seconds"] = args.poll_interval
    if getattr(args, "batch_size", None) is not None:
        changes["worker_batch_size"] = args.batch_size
    if changes:
        settings = settings.with_overrides(**changes)
    try:
        settings.validate()
    except AgentCoreError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return 2
    container = build_container(settings)
    if container.queue is None:  # pragma: no cover - always wired by build_container
        print("error: task queue is not configured", file=sys.stderr)
        container.close()
        return 2
    worker = TaskWorker(
        queue=container.queue,
        tasks=container.tasks,
        runtime=container.runtime,
        clock=container.clock,
        logger=container.logger,
        poll_interval_seconds=settings.worker_poll_interval_seconds,
        batch_size=settings.worker_batch_size,
        recover_on_start=not args.no_recover,
    )
    try:
        if args.once:
            recovered = 0 if args.no_recover else worker.recover()
            report = worker.run_once()
            print(json.dumps({"recovered": recovered, "report": report.to_dict()}), flush=True)
            return 0
        stop = threading.Event()

        def _request_stop(signum: int, _frame: object) -> None:
            print(json.dumps({"event": "worker.stopping", "signal": signum}), flush=True)
            stop.set()

        signal.signal(signal.SIGTERM, _request_stop)
        signal.signal(signal.SIGINT, _request_stop)
        worker.start()
        print(
            json.dumps(
                {
                    "event": "worker.starting",
                    "db": settings.db_path,
                    "poll_interval_seconds": settings.worker_poll_interval_seconds,
                    "batch_size": settings.worker_batch_size,
                    "recover_on_start": not args.no_recover,
                }
            ),
            flush=True,
        )
        while not stop.wait(0.5):
            pass
        return 0
    finally:
        worker.stop()
        container.close()


def _demo(args: argparse.Namespace) -> int:
    """Run the full vertical slice in-process and print a JSON report."""
    from ..agents.service import RegisterAgentRequest

    settings = Settings.from_env()
    if getattr(args, "db", None) is not None:
        settings = settings.with_overrides(db_path=args.db)
    container = build_container(settings)
    try:
        agent = container.agents.register(
            RegisterAgentRequest(
                name="demo-agent",
                description="vertical slice demo agent",
                capabilities=("echo", "arithmetic"),
                allowed_tools=frozenset({"echo", "math.evaluate"}),
            )
        )
        configuration = container.agents.configuration(agent.id)
        session = container.sessions.create(agent_id=agent.id, title="demo session")
        session = container.sessions.activate(session.id)
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="echo hello",
            input={"tool": "echo", "arguments": {"message": "hello from SELF Agent Core"}},
        )
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        history = container.tasks.history(task.id)
        print(
            json.dumps(
                {
                    "agent": agent.to_dict(),
                    "configuration_tools": [t["name"] for t in configuration["tool_schemas"]],
                    "session": session.to_dict(),
                    "task": report.task.to_dict(),
                    "history_transitions": [t.to_dict() for t in history.transitions],
                    "history_tool_executions": history.tool_executions,
                },
                indent=2,
                default=str,
            )
        )
        return 0
    finally:
        container.close()


if __name__ == "__main__":
    raise SystemExit(main())
