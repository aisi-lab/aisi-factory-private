"""Impact Engine: confirmed dependencies only; incomplete analysis says UNKNOWN."""

from __future__ import annotations

from typing import Any

from .memory import ProjectMemory
from .registry import ProjectRegistry


class ImpactEngine:
    def __init__(self, store):
        self.store = store
        self.registry = ProjectRegistry(store)
        self.memory = ProjectMemory(store)

    def _targets(self, project_id: str, symbol: str | None, file: str | None) -> tuple[list[str], list[str], bool]:
        with self.store.connect() as conn:
            if symbol:
                rows = conn.execute(
                    "SELECT symbol_id, file_path FROM symbols WHERE project_id = ? "
                    "AND (symbol_id = ? OR qualname = ?)", (project_id, symbol, symbol),
                ).fetchall()
                if rows:
                    return [r["symbol_id"] for r in rows], sorted({r["file_path"] for r in rows}), True
                return [], [], False
            if file:
                rows = conn.execute(
                    "SELECT symbol_id, file_path FROM symbols WHERE project_id = ? AND file_path = ?",
                    (project_id, file),
                ).fetchall()
                if rows:
                    return [r["symbol_id"] for r in rows], [file], True
                return [], [file], False
        return [], [], False

    def analyze(self, project_id: str, *, symbol: str | None = None, file: str | None = None) -> dict[str, Any]:
        self.registry.get(project_id)
        targets, files, resolved = self._targets(project_id, symbol, file)
        result: dict[str, Any] = {
            "project_id": project_id,
            "target": {"symbol": symbol, "file": file},
            "resolved": resolved,
            "uses": [], "used_by": [], "tests": [], "related_memory": [],
            "status": "OK" if resolved else "UNKNOWN",
            "limitations": [],
        }
        if not resolved:
            result["limitations"].append("target symbol/file not found in code map")
            result["status"] = "UNKNOWN"
            return result
        placeholders = ",".join("?" for _ in targets)
        with self.store.connect() as conn:
            uses = conn.execute(
                f"SELECT dst_symbol_id, kind FROM dependencies WHERE project_id = ? "
                f"AND src_symbol_id IN ({placeholders}) ORDER BY dst_symbol_id",
                [project_id] + targets,
            ).fetchall()
            used_by = conn.execute(
                f"SELECT src_symbol_id, kind FROM dependencies WHERE project_id = ? "
                f"AND dst_symbol_id IN ({placeholders}) ORDER BY src_symbol_id",
                [project_id] + targets,
            ).fetchall()
            # Reverse dependency closure (bounded) so tests of callers are included.
            closure = set(targets)
            frontier = list(targets)
            for _ in range(4):
                if not frontier:
                    break
                marks = ",".join("?" for _ in frontier)
                rows = conn.execute(
                    f"SELECT src_symbol_id FROM dependencies WHERE project_id = ? "
                    f"AND dst_symbol_id IN ({marks})", [project_id] + frontier,
                ).fetchall()
                nxt = [r["src_symbol_id"] for r in rows if r["src_symbol_id"] not in closure]
                closure.update(nxt)
                frontier = nxt
            marks = ",".join("?" for _ in closure)
            tests = conn.execute(
                f"SELECT DISTINCT test_file, test_symbol_id, target_symbol_id, evidence "
                f"FROM test_links WHERE project_id = ? AND target_symbol_id IN ({marks}) "
                f"ORDER BY test_file", [project_id] + list(closure),
            ).fetchall()
        result["uses"] = [dict(r) for r in uses]
        result["used_by"] = [dict(r) for r in used_by]
        result["tests"] = [dict(r) for r in tests]
        if not tests:
            result["limitations"].append("no confirmed test links; related tests UNKNOWN")
        for item in self.memory.list(project_id):
            ref = item["source_ref"]
            haystack = f"{ref} {item['fact']}"
            if any(f in haystack for f in files) and item["verified"]:
                result["related_memory"].append({
                    "memory_id": item["memory_id"], "kind": item["kind"],
                    "title": item["title"], "source_ref": ref,
                })
        unknown_calls = 0
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT SUM(unknown_call) AS n FROM index_runs WHERE project_id = ?", (project_id,)
            ).fetchone()
            unknown_calls = row["n"] or 0
        if unknown_calls:
            result["limitations"].append(
                f"{unknown_calls} dynamic/unresolved calls across the project were not treated as confirmed"
            )
        return result
