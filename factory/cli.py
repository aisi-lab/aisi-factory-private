"""Command-line interface for the AISI FACTORY executable core (M2 + M3)."""

from __future__ import annotations

import argparse
import json
from typing import Any

from .orchestrator import Orchestrator
from .worker import WorkerManager


def _print(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="factory")
    parser.add_argument("--root", required=True, help="isolated runtime directory")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="create SQLite schema")

    create = sub.add_parser("create-task", help="create a task")
    create.add_argument("--task-id")
    create.add_argument("--type", default="TASK")
    create.add_argument("--content", default="ok")
    create.add_argument("--fail-times", type=int, default=0)
    create.add_argument("--priority", default="P1")
    create.add_argument("--max-attempts", type=int, default=3)
    create.add_argument("--correlation-id")
    create.add_argument("--idempotency-key")
    create.add_argument("--depends-on", default="", help="comma-separated task IDs")

    dep = sub.add_parser("add-dependency", help="add a dependency edge")
    dep.add_argument("--task-id", required=True)
    dep.add_argument("--depends-on", required=True)

    graph = sub.add_parser("graph", help="show DAG state")
    graph.add_argument("--json", action="store_true", help="force JSON output")

    run = sub.add_parser("run", help="process tasks with the main worker")
    run.add_argument("--limit", type=int, default=10)
    run.add_argument("--worker-id", default="main")
    run.add_argument("--lease-seconds", type=int, default=30)

    worker = sub.add_parser("worker", help="run a named local worker")
    worker.add_argument("--worker-id", required=True)
    worker.add_argument("--limit", type=int, default=1)
    worker.add_argument("--lease-seconds", type=int, default=30)

    show = sub.add_parser("show", help="show task, messages, events")
    show.add_argument("--task-id", required=True)

    verify = sub.add_parser("verify", help="re-verify task artifact")
    verify.add_argument("--task-id", required=True)

    dl = sub.add_parser("dead-letter", help="list dead-letter entries")
    dl.add_argument("--task-id")

    return parser


def _print_graph(factory: Orchestrator) -> None:
    data = factory.graph()
    print("TASK                 GRAPH_STATE  EXEC_STATUS  DEPENDS_ON                 WORKER        ATTEMPTS")
    for node in data["nodes"]:
        deps = ",".join(node["depends_on"]) or "-"
        worker = node["worker_id"] or "-"
        print(
            f"{node['task_id']:<20} {node['graph_state']:<12} {node['execution_status']:<12} "
            f"{deps:<24} {worker:<12} {node['attempts']}"
        )
    print(f"\nedges: {len(data['edges'])}")


def main() -> None:
    args = build_parser().parse_args()
    factory = Orchestrator(args.root)

    if args.command == "init-db":
        _print({"root": str(factory.db.root), "db": str(factory.db.db_path), "initialized": True})
    elif args.command == "create-task":
        deps = [item.strip() for item in args.depends_on.split(",") if item.strip()]
        task = factory.create_task(
            task_id=args.task_id,
            task_type=args.type,
            payload={"content": args.content, "fail_times": args.fail_times},
            priority=args.priority,
            max_attempts=args.max_attempts,
            correlation_id=args.correlation_id,
            idempotency_key=args.idempotency_key,
            depends_on=deps,
        )
        _print(task)
    elif args.command == "add-dependency":
        factory.add_dependency(args.task_id, args.depends_on)
        _print({"task_id": args.task_id, "depends_on": args.depends_on, "added": True})
    elif args.command == "graph":
        if args.json:
            _print(factory.graph())
        else:
            _print_graph(factory)
    elif args.command == "run":
        _print(factory.run_once(args.limit, worker_id=args.worker_id, lease_seconds=args.lease_seconds))
    elif args.command == "worker":
        manager = WorkerManager(args.root, lease_seconds=args.lease_seconds)
        _print(manager.run_until_empty(args.worker_id, max_tasks=args.limit))
    elif args.command == "show":
        _print(factory.show(args.task_id))
    elif args.command == "verify":
        _print(factory.verify_task(args.task_id))
    elif args.command == "dead-letter":
        if args.task_id:
            _print(factory.get_dead_letter(args.task_id))
        else:
            with factory.db.connect() as conn:
                rows = conn.execute("SELECT * FROM dead_letter ORDER BY created_at").fetchall()
            _print([dict(row) for row in rows])


if __name__ == "__main__":
    main()
