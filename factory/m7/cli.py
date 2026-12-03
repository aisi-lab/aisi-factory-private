"""CLI entrypoint: python3 -m factory.m7.cli <command> ..."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from .code_map import CodeMap
from .context import SmartContext
from .impact import ImpactEngine
from .memory import ProjectMemory
from .registry import ProjectRegistry
from .store import M7Store


def _emit(data: Any, out: str | None = None) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2) if not isinstance(data, str) else data
    if out:
        path = Path(out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")
        print(f"saved: {path}")
    print(text)


def main() -> None:  # pragma: no cover - manual entrypoint
    parser = argparse.ArgumentParser(prog="python3 -m factory.m7.cli")
    parser.add_argument("--index-root", default="demo_runtime/m7", help="store location, outside source analysis")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("register")
    p.add_argument("--project-id", required=True)
    p.add_argument("--root", required=True)
    p.add_argument("--source-dir", action="append", default=None)
    p.add_argument("--test-dir", action="append", default=None)
    p.add_argument("--deny", action="append", default=None)

    p = sub.add_parser("index")
    p.add_argument("--project-id", required=True)

    p = sub.add_parser("impact")
    p.add_argument("--project-id", required=True)
    p.add_argument("--symbol")
    p.add_argument("--file")

    p = sub.add_parser("context")
    p.add_argument("--project-id", required=True)
    p.add_argument("--goal", required=True)
    p.add_argument("--symbol")
    p.add_argument("--file")
    p.add_argument("--level", default="L1", choices=["L0", "L1", "L2", "L3"])
    p.add_argument("--budget", type=int, default=12000)
    p.add_argument("--checkpoint")
    p.add_argument("--out")

    p = sub.add_parser("memory-add")
    p.add_argument("--project-id", required=True)
    p.add_argument("--kind", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--fact", required=True)
    p.add_argument("--source-ref", required=True)
    p.add_argument("--actor", default="owner")
    p.add_argument("--verified", action="store_true")

    p = sub.add_parser("checkpoint-save")
    p.add_argument("--project-id", required=True)
    p.add_argument("--checkpoint-id", required=True)
    p.add_argument("--label", required=True)
    p.add_argument("--state", required=True, help="JSON object")
    p.add_argument("--source-ref", required=True)

    p = sub.add_parser("checkpoint-show")
    p.add_argument("--checkpoint-id", required=True)

    p = sub.add_parser("verify")
    p.add_argument("--project-id", required=True)

    p = sub.add_parser("list")
    p.add_argument("--project-id")

    args = parser.parse_args()
    store = M7Store(args.index_root)

    if args.command == "register":
        _emit(ProjectRegistry(store).register(
            args.project_id, args.root,
            source_dirs=args.source_dir, test_dirs=args.test_dir, deny_patterns=args.deny,
        ))
    elif args.command == "index":
        _emit(CodeMap(store).index(args.project_id))
    elif args.command == "impact":
        _emit(ImpactEngine(store).analyze(args.project_id, symbol=args.symbol, file=args.file))
    elif args.command == "context":
        pack = SmartContext(store).build(
            args.project_id, args.goal, symbol=args.symbol, file=args.file,
            level=args.level, budget=args.budget, checkpoint_id=args.checkpoint,
        )
        _emit(pack, args.out)
    elif args.command == "memory-add":
        _emit(ProjectMemory(store).add(
            args.project_id, args.kind, args.title, args.fact, args.source_ref,
            actor=args.actor, verified=args.verified,
        ))
    elif args.command == "checkpoint-save":
        _emit(ProjectMemory(store).save_checkpoint(
            args.project_id, args.checkpoint_id, args.label,
            json.loads(args.state), args.source_ref,
        ))
    elif args.command == "checkpoint-show":
        _emit(ProjectMemory(store).get_checkpoint(args.checkpoint_id) or {"status": "UNKNOWN"})
    elif args.command == "verify":
        registry = ProjectRegistry(store)
        project = registry.get(args.project_id)
        root = Path(project["root_path"])
        changed = []
        for relative, recorded in CodeMap(store).file_hashes(args.project_id).items():
            path = root / relative
            actual = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "MISSING"
            if actual != recorded:
                changed.append({"file": relative, "recorded": recorded, "actual": actual})
        _emit({"project_id": args.project_id, "files_checked": len(
            CodeMap(store).file_hashes(args.project_id)), "changed": changed})
    elif args.command == "list":
        _emit(ProjectRegistry(store).list() if not args.project_id else
              ProjectMemory(store).list(args.project_id))


if __name__ == "__main__":
    main()
