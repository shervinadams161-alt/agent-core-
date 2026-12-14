"""CLI entry point: ``python -m agent_core serve`` and ``python -m agent_core demo``."""

from __future__ import annotations

import argparse
import json
import sys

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

    args = parser.parse_args(argv)
    if args.command == "serve":
        return _serve(args)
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
    print(
        json.dumps(
            {
                "event": "server.starting",
                "host": host,
                "port": port,
                "db": settings.db_path,
                "auth_enforced": bool(settings.api_token),
                "operator_actions_enabled": bool(settings.operator_key),
            }
        ),
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print(json.dumps({"event": "server.stopping"}), flush=True)
    finally:
        server.shutdown()
        container.close()
    return 0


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
