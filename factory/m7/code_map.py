"""Read-only AST index of Python source: symbols, imports, confirmed calls, tests."""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
from typing import Any

from ..ids import new_id, utc_now
from .registry import ProjectRegistry, is_denied, safe_resolve


def _module_name(relative: str) -> str:
    parts = relative.replace("\\", "/")[:-3].split("/") if relative.endswith(".py") else relative.split("/")
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _package_parts(relative: str) -> list[str]:
    parts = _module_name(relative).split(".") if _module_name(relative) else []
    return parts[:-1] if not relative.endswith("__init__.py") and parts else parts


class _SymbolVisitor(ast.NodeVisitor):
    def __init__(self):
        self.symbols: list[dict[str, Any]] = []
        self.scope: list[str] = []

    def visit_ClassDef(self, node):
        self._add(node, "class")
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_FunctionDef(self, node):
        self._add(node, "function")
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_AsyncFunctionDef(self, node):
        self.visit_FunctionDef(node)  # type: ignore[arg-type]

    def _add(self, node, kind):
        self.symbols.append({
            "kind": kind,
            "name": node.name,
            "qualname": ".".join(self.scope + [node.name]),
            "line": node.lineno,
            "end_line": getattr(node, "end_lineno", node.lineno) or node.lineno,
        })


class _CallVisitor(ast.NodeVisitor):
    def __init__(self, file_symbols: list[dict[str, Any]], local_names: dict[str, str],
                 imported: dict[str, tuple[str, str | None]], qual_to_id: dict[str, str] | None = None):
        self.file_symbols = file_symbols
        self.local_names = local_names
        self.qual_to_id = qual_to_id or {}
        self.imported = imported
        self.scope_stack: list[str] = []
        self.name_stack: list[str] = []
        self.calls: list[dict[str, Any]] = []
        self.unknown = 0

    def _current(self) -> str | None:
        return self.scope_stack[-1] if self.scope_stack else None

    def visit_FunctionDef(self, node):
        self.name_stack.append(node.name)
        qual = ".".join(self.name_stack)
        resolved = next((s["qualname"] for s in self.file_symbols
                         if s["qualname"].endswith("." + qual)), qual)
        self.scope_stack.append(self.qual_to_id.get(resolved, resolved))
        self.generic_visit(node)
        self.scope_stack.pop()
        self.name_stack.pop()

    def visit_AsyncFunctionDef(self, node):
        self.visit_FunctionDef(node)  # type: ignore[arg-type]

    def visit_ClassDef(self, node):
        self.name_stack.append(node.name)
        qual = ".".join(self.name_stack)
        resolved = next((s["qualname"] for s in self.file_symbols
                         if s["qualname"].endswith("." + qual)), qual)
        self.scope_stack.append(self.qual_to_id.get(resolved, resolved))
        self.generic_visit(node)
        self.scope_stack.pop()
        self.name_stack.pop()

    def visit_Call(self, node):
        caller = self._current()
        if caller is None:
            self.generic_visit(node)
            return
        target = None
        name = None
        func = node.func
        if isinstance(func, ast.Name):
            name = func.id
            if name in self.local_names:
                target = self.local_names[name]
            elif name in self.imported:
                target = self.imported[name][1]
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            name = func.attr
            base = func.value.id
            if base in self.imported:
                target = self.imported[base][1]
                if target:
                    target = target + "::" + name
            elif base in self.local_names:
                candidate = self.local_names[base] + "." + name
                target = candidate if any(s["qualname"] == candidate for s in self.file_symbols) else None
        if target:
            self.calls.append({
                "caller": caller,
                "callee_name": name or "<unknown>",
                "line": node.lineno,
                "resolved": target,
                "confidence": "confirmed",
            })
        else:
            self.unknown += 1
            if name:
                self.calls.append({
                    "caller": caller,
                    "callee_name": name,
                    "line": node.lineno,
                    "resolved": None,
                    "confidence": "UNKNOWN",
                })
        self.generic_visit(node)


class CodeMap:
    def __init__(self, store):
        self.store = store
        self.registry = ProjectRegistry(store)

    def index(self, project_id: str) -> dict[str, Any]:
        project = self.registry.get(project_id)
        root = Path(project["root_path"])
        deny = project["deny_patterns"]
        files: list[tuple[str, Path, bool]] = []
        seen: set[str] = set()
        for directory, is_test in (
            [(d, False) for d in project["source_dirs"]] + [(d, True) for d in project["test_dirs"]]
        ):
            base = safe_resolve(root / directory, root)
            for path in sorted(base.rglob("*.py")):
                if path.is_symlink():
                    continue
                resolved = safe_resolve(path, root)
                relative = resolved.relative_to(root).as_posix()
                if relative in seen or is_denied(relative, deny):
                    continue
                seen.add(relative)
                files.append((relative, resolved, is_test or any(
                    relative.startswith(t.rstrip("/") + "/") for t in project["test_dirs"] if t != "."
                )))
        known_files = {rel for rel, _, _ in files}
        file_hashes: dict[str, str] = {}
        all_symbols: dict[str, list[dict[str, Any]]] = {}
        symbol_index: dict[str, str] = {}  # qualname -> symbol_id
        version_id = new_id("idxv")
        stamp = utc_now()

        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO index_versions (version_id,project_id,commit_sha,branch,file_count,created_at) "
                "VALUES (?,?,?,?,?,?)",
                (version_id, project_id, project["commit_sha"], project["branch"], len(files), stamp),
            )
            conn.execute("DELETE FROM files WHERE project_id = ?", (project_id,))
            conn.execute("DELETE FROM symbols WHERE project_id = ?", (project_id,))
            conn.execute("DELETE FROM imports WHERE project_id = ?", (project_id,))
            conn.execute("DELETE FROM calls WHERE project_id = ?", (project_id,))
            conn.execute("DELETE FROM dependencies WHERE project_id = ?", (project_id,))
            conn.execute("DELETE FROM test_links WHERE project_id = ?", (project_id,))

            for relative, path, is_test in files:
                raw = path.read_bytes()
                sha = hashlib.sha256(raw).hexdigest()
                file_hashes[relative] = sha
                try:
                    tree = ast.parse(raw.decode("utf-8"), filename=relative)
                except (SyntaxError, UnicodeDecodeError):
                    continue
                visitor = _SymbolVisitor()
                visitor.visit(tree)
                module_qual = _module_name(relative)
                module_id = f"{relative}::<module>"
                symbols = [{"kind": "module", "name": module_qual, "qualname": module_qual,
                            "line": 1, "end_line": len(raw.splitlines())}]
                symbols.extend(visitor.symbols)
                for item in symbols:
                    if item["kind"] != "module":
                        item.setdefault("qualname", item["name"])
                        item["qualname"] = module_qual + "." + item["qualname"]
                all_symbols[relative] = symbols
                for item in symbols:
                    sid = f"{relative}::{item['qualname']}"
                    symbol_index[item["qualname"]] = sid
                    conn.execute(
                        "INSERT INTO symbols (project_id,symbol_id,kind,name,qualname,file_path,line,end_line) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (project_id, sid, item["kind"], item["name"], item["qualname"],
                         relative, item["line"], item["end_line"]),
                    )
                conn.execute(
                    "INSERT INTO files (project_id,path,sha256,size,lines,is_test,indexed_at,version_id) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (project_id, relative, sha, len(raw), len(raw.splitlines()), int(is_test), stamp, version_id),
                )

            def resolve_module(module: str | None, level: int, src_file: str) -> str | None:
                if level:
                    pkg = _package_parts(src_file)
                    if level > 1:
                        pkg = pkg[:-(level - 1)] if len(pkg) >= level - 1 else []
                    parts = pkg + (module.split(".") if module else [])
                else:
                    parts = module.split(".") if module else []
                for candidate in ("/".join(parts) + ".py", "/".join(parts) + "/__init__.py"):
                    if candidate in known_files:
                        return candidate
                return None

            dep_count = 0
            unknown_calls = 0
            for relative, _, is_test in files:
                try:
                    tree = ast.parse((root / relative).read_text(encoding="utf-8"), filename=relative)
                except (SyntaxError, UnicodeDecodeError, OSError):
                    continue
                module_id = f"{relative}::{_module_name(relative)}"
                qual_to_id = {
                    s["qualname"]: f"{relative}::{s['qualname']}"
                    for s in all_symbols.get(relative, [])
                }
                local_names = {
                    s["name"]: f"{relative}::{s['qualname']}"
                    for s in all_symbols.get(relative, []) if s["kind"] != "module"
                }
                imported: dict[str, tuple[str, str | None]] = {}
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            target_file = resolve_module(alias.name, 0, relative)
                            if not target_file:
                                continue
                            dst = f"{target_file}::{_module_name(target_file)}"
                            conn.execute(
                                "INSERT OR IGNORE INTO imports (project_id,src_file,module,symbol,alias,line,resolved_file,confidence) "
                                "VALUES (?,?,?,?,?,?,?,?)",
                                (project_id, relative, alias.name, None, alias.asname, node.lineno, target_file, "confirmed"),
                            )
                            conn.execute(
                                "INSERT OR IGNORE INTO dependencies (project_id,src_symbol_id,dst_symbol_id,kind,confidence) "
                                "VALUES (?,?,?,?,?)", (project_id, module_id, dst, "import", "confirmed"),
                            )
                            dep_count += 1
                            if alias.asname:
                                imported[alias.asname] = (target_file, dst)
                            else:
                                imported[alias.name.split(".")[0]] = (target_file, dst)
                    elif isinstance(node, ast.ImportFrom):
                        target_file = resolve_module(node.module, node.level, relative)
                        for alias in node.names:
                            conn.execute(
                                "INSERT OR IGNORE INTO imports (project_id,src_file,module,symbol,alias,line,resolved_file,confidence) "
                                "VALUES (?,?,?,?,?,?,?,?)",
                                (project_id, relative, node.module or "", alias.name, alias.asname,
                                 node.lineno, target_file, "confirmed" if target_file else "UNKNOWN"),
                            )
                            dst = None
                            if target_file:
                                dst = f"{target_file}::{_module_name(target_file)}"
                                conn.execute(
                                    "INSERT OR IGNORE INTO dependencies (project_id,src_symbol_id,dst_symbol_id,kind,confidence) "
                                    "VALUES (?,?,?,?,?)", (project_id, module_id, dst, "import", "confirmed"),
                                )
                                dep_count += 1
                                qualified = next((f"{target_file}::{s['qualname']}" for s in
                                                  all_symbols.get(target_file, []) if s["name"] == alias.name), None)
                                if qualified:
                                    local_names[alias.asname or alias.name] = qualified
                            key = alias.asname or alias.name
                            if target_file and node.module:
                                imported[key] = (target_file, dst)
                            if is_test and target_file and not target_files_are_tests(target_file, all_symbols, project):
                                test_target = f"{target_file}::{_module_name(target_file)}"
                                conn.execute(
                                    "INSERT OR IGNORE INTO test_links (project_id,test_file,test_symbol_id,target_symbol_id,evidence,confidence) "
                                    "VALUES (?,?,?,?,?,?)",
                                    (project_id, relative, module_id, test_target, "import", "confirmed"),
                                )

                calls = _CallVisitor(all_symbols.get(relative, []), local_names, imported, qual_to_id)
                calls.visit(tree)
                unknown_calls += calls.unknown
                for call in calls.calls:
                    conn.execute(
                        "INSERT OR IGNORE INTO calls (project_id,caller_symbol_id,callee_name,line,resolved_symbol_id,confidence) "
                        "VALUES (?,?,?,?,?,?)",
                        (project_id, call["caller"], call["callee_name"], call["line"],
                         call["resolved"], call["confidence"]),
                    )
                    if call["confidence"] == "confirmed" and call["resolved"]:
                        conn.execute(
                            "INSERT OR IGNORE INTO dependencies (project_id,src_symbol_id,dst_symbol_id,kind,confidence) "
                            "VALUES (?,?,?,?,?)",
                            (project_id, call["caller"], call["resolved"], "call", "confirmed"),
                        )
                        dep_count += 1
                        if is_test:
                            conn.execute(
                                "INSERT OR IGNORE INTO test_links (project_id,test_file,test_symbol_id,target_symbol_id,evidence,confidence) "
                                "VALUES (?,?,?,?,?,?)",
                                (project_id, relative, call["caller"], call["resolved"], "call", "confirmed"),
                            )
            conn.execute(
                "INSERT INTO index_runs (project_id,files,symbols,deps,unknown_call,created_at) VALUES (?,?,?,?,?,?)",
                (project_id, len(files), sum(len(v) for v in all_symbols.values()), dep_count, unknown_calls, utc_now()),
            )
        return {
            "project_id": project_id,
            "index_version": version_id,
            "files": len(files),
            "symbols": sum(len(v) for v in all_symbols.values()),
            "confirmed_dependencies": dep_count,
            "unknown_calls": unknown_calls,
            "branch": project["branch"],
            "commit_sha": project["commit_sha"] or "UNKNOWN",
        }

    def file_hashes(self, project_id: str) -> dict[str, str]:
        with self.store.connect() as conn:
            rows = conn.execute("SELECT path, sha256 FROM files WHERE project_id = ?", (project_id,)).fetchall()
        return {r["path"]: r["sha256"] for r in rows}


def target_files_are_tests(target_file: str, all_symbols: dict[str, list[dict[str, Any]]], project: dict[str, Any]) -> bool:
    return any(target_file.startswith(t.rstrip("/") + "/") for t in project["test_dirs"] if t != ".")
