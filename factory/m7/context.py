"""Smart Context Pack: L0-L3, budgeted, evidence-backed, no invented facts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .impact import ImpactEngine
from .memory import FactoryMemory, MemoryGraph, ProjectMemory
from .registry import ProjectRegistry, safe_resolve

LEVELS = ("L0", "L1", "L2", "L3")


class SmartContext:
    def __init__(self, store):
        self.store = store
        self.registry = ProjectRegistry(store)
        self.memory = ProjectMemory(store)
        self.impact = ImpactEngine(store)
        self.factory_memory = FactoryMemory(store)
        self.graph = MemoryGraph(store)

    def build(
        self,
        project_id: str,
        goal: str,
        *,
        symbol: str | None = None,
        file: str | None = None,
        level: str = "L1",
        budget: int = 12000,
        checkpoint_id: str | None = None,
        task_id: str | None = None,
        role: str | None = None,
        include_factory: bool = False,
    ) -> dict[str, Any]:
        if level not in LEVELS:
            raise ValueError("level must be L0, L1, L2 or L3")
        project = self.registry.get(project_id)
        impact = self.impact.analyze(project_id, symbol=symbol, file=file)
        root = Path(project["root_path"]).resolve()
        if checkpoint_id:
            cp = self.memory.get_checkpoint(checkpoint_id)
            # Codex contract correction: explicit checkpoint_id must
            # match the requested project; reject cross-project.
            if cp is not None and cp.get("project_id") != project_id:
                raise PermissionError(
                    f"checkpoint {checkpoint_id!r} belongs to project "
                    f"{cp.get('project_id')!r}, not {project_id!r}"
                )
        else:
            cp = self.memory.last_checkpoint(project_id)

        # Codex final addressed-context checkpoint guard
        # (20261127T131621Z).  When task_id is given, the checkpoint
        # that feeds the pack must bind to this task and be safe:
        #   * verified = 1
        #   * state is a dict and state.task_id == task_id
        #   * source_ref passes _source_ok against the project root
        # Explicit checkpoint_id that fails any of these raises
        # ValueError; a default last_checkpoint that fails is simply
        # omitted and a limitation names the reason.  Legacy callers
        # that pass no new kwargs see no change.
        cp_omit_reason: str | None = None
        if task_id is not None and cp is not None:
            ok, why = self._checkpoint_binds_task(cp, task_id, root)
            if not ok:
                if checkpoint_id:
                    raise ValueError(
                        f"checkpoint {cp.get('checkpoint_id')!r} does not "
                        f"bind to task {task_id!r}: {why}"
                    )
                cp_omit_reason = why
                cp = None
        memory = self.memory.list(project_id)
        # Codex blocker: when task_id is given, memory-derived top-level
        # fields must be filtered to rows linked to the task (plus
        # explicitly unlinked policy — constraints with no link row).
        # Role filter and verified filter also propagate so that a role
        # mismatch, an unverified fact or an off-task fact cannot appear
        # anywhere in JSON or rendered text.
        if task_id is not None:
            raw_links = self.graph.links_for_task(project_id, task_id, role=role)
            linked_mem_ids: set[str] = set()
            linked_decision_ids: set[str] = set()
            for link in raw_links:
                # Codex blocker 2: explicit opt-in applies to every
                # path.  A factory-scope link cannot surface top-level
                # fields when include_factory=False.
                if link["memory_scope"] == "factory" and not include_factory:
                    continue
                linked_mem_ids.add(link["memory_id"])
                if link["decision_memory_id"]:
                    linked_decision_ids.add(link["decision_memory_id"])
            allowed_ids = linked_mem_ids | linked_decision_ids

            def _visible(m: dict[str, Any]) -> bool:
                # Codex blocker 3: unverified linked facts hidden from
                # context.  Project-scope rows surface only when linked
                # to the task; factory rows are already excluded above.
                # Codex HTTP blocker 20261127T130253Z: top-level
                # constraints / test_results / next_step also obey
                # source provenance.  A linked row whose source_ref is
                # missing, secret-looking, a DB file or outside the
                # registered root never reaches rendered.
                if m["memory_id"] not in allowed_ids:
                    return False
                if int(m.get("verified", 0)) != 1:
                    return False
                ok, _ = self._source_ok(root, m.get("scope", "project"),
                                         m["source_ref"])
                return ok

            memory = [m for m in memory if _visible(m)]
        tests = [m for m in memory if m["kind"] == "test_result"][-5:]
        constraints = [m for m in memory if m["kind"] == "constraint"][-5:]
        next_steps = [m for m in memory if m["kind"] == "next_step"]
        pack: dict[str, Any] = {
            "pack_id": f"ctx-{project_id}-{level}",
            "level": level,
            "budget_chars": budget,
            "goal": goal,
            "constraints": [
                f"git commit: {project['commit_sha'] or 'UNKNOWN'}",
                f"branch: {project['branch'] or 'UNKNOWN'}",
                "external LLM calls are disabled",
                "read-only analysis of the source tree",
            ] + [f"{m['title']}: {m['fact']} [{m['source_ref']}]" for m in constraints],
            "target": impact["target"],
            "status": impact["status"],
            "locations": [],
            "dependencies": {},
            "tests": [],
            "snippets": [],
            "test_results": [],
            "checkpoint": None,
            "next_step": None,
            "limitations": list(impact["limitations"]),
            "omitted": [],
        }
        if cp:
            pack["checkpoint"] = {
                "checkpoint_id": cp["checkpoint_id"], "label": cp["label"],
                "state": cp["state"], "source_ref": cp["source_ref"], "verified": bool(cp["verified"]),
            }
        else:
            if cp_omit_reason:
                pack["limitations"].append(
                    f"default checkpoint omitted for task {task_id}: {cp_omit_reason}"
                )
            else:
                pack["limitations"].append("no confirmed checkpoint available")
        if next_steps:
            last = next_steps[-1]
            pack["next_step"] = {"title": last["title"], "fact": last["fact"],
                                 "source_ref": last["source_ref"]}
        else:
            pack["limitations"].append("no evidence-backed next step recorded")

        index = LEVELS.index(level)
        if index >= 0:
            with self.store.connect() as conn:
                if symbol:
                    rows = conn.execute(
                        "SELECT symbol_id,qualname,file_path,line,end_line FROM symbols "
                        "WHERE project_id=? AND (symbol_id=? OR qualname=?)", (project_id, symbol, symbol),
                    ).fetchall()
                elif file:
                    rows = conn.execute(
                        "SELECT symbol_id,qualname,file_path,line,end_line FROM symbols "
                        "WHERE project_id=? AND file_path=?", (project_id, file),
                    ).fetchall()
                else:
                    rows = []
            pack["locations"] = [dict(r) for r in rows]
        if index >= 1:
            pack["dependencies"] = {
                "uses": impact["uses"], "used_by": impact["used_by"],
            }
            pack["tests"] = impact["tests"]
            pack["test_results"] = [
                {"title": m["title"], "fact": m["fact"], "source_ref": m["source_ref"]} for m in tests
            ]
        if index >= 2:
            for loc in pack["locations"]:
                path = safe_resolve(root / loc["file_path"], root)
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                snippet = "\n".join(lines[max(0, loc["line"] - 1):loc["end_line"]])
                pack["snippets"].append({
                    "symbol_id": loc["symbol_id"],
                    "file": loc["file_path"],
                    "lines": f"{loc['line']}-{loc['end_line']}",
                    "code": snippet,
                })
        if index >= 3 and pack["locations"]:
            modules = sorted({loc["file_path"].rsplit("/", 1)[0] for loc in pack["locations"]})
            pack["wider_files"] = modules

        # Addressed context: task_id and/or role add explicit joins. Kept
        # strictly additive so existing callers see byte-identical packs
        # when no new kwarg is passed.
        if task_id is not None or role is not None:
            task_block: dict[str, Any] = {
                "task_id": task_id, "role": role,
                "links": [], "decisions": [], "evidence": [], "next_steps": [],
            }
            if task_id is not None:
                raw_links = self.graph.links_for_task(project_id, task_id, role=role)
                # Codex blockers 2 + 3 + source-provenance: factory
                # opt-in, verified-only, and a resolvable, non-secret
                # source_ref under the registered project root apply to
                # every path, not only the factory block.
                drop_reasons: list[str] = []

                def _link_allowed(link: dict[str, Any]) -> bool:
                    if link["memory_scope"] == "factory" and not include_factory:
                        return False
                    if not self._memory_verified(link["memory_id"]):
                        return False
                    ok, why = self._source_ok(root, link["memory_scope"],
                                               link["memory_source_ref"])
                    if not ok:
                        drop_reasons.append(
                            f"link {link['link_id']} dropped: {why}"
                        )
                        return False
                    return True

                links = [link for link in raw_links if _link_allowed(link)]
                if drop_reasons:
                    pack["limitations"].append(
                        f"task links hidden by source provenance: {'; '.join(drop_reasons[:5])}"
                    )
                task_block["links"] = [
                    {
                        "link_id": link["link_id"],
                        "memory_id": link["memory_id"],
                        "role": link["role"],
                        "decision_memory_id": link["decision_memory_id"],
                        "evidence_ref": link["evidence_ref"],
                        "memory_kind": link["memory_kind"],
                        "memory_title": link["memory_title"],
                        "memory_fact": link["memory_fact"],
                        "memory_source_ref": link["memory_source_ref"],
                        "memory_scope": link["memory_scope"],
                        "memory_scope_policy": link["memory_scope_policy"],
                    }
                    for link in links
                ]
                decision_drops: list[str] = []
                task_block["decisions"] = []
                for d in self.graph.decisions_for_task(project_id, task_id, role=role):
                    if d["scope"] == "factory" and not include_factory:
                        continue
                    if int(d.get("verified", 0)) != 1:
                        continue
                    ok, why = self._source_ok(root, d["scope"], d["source_ref"])
                    if not ok:
                        decision_drops.append(f"decision {d['memory_id']}: {why}")
                        continue
                    task_block["decisions"].append({
                        "memory_id": d["memory_id"], "title": d["title"],
                        "fact": d["fact"], "source_ref": d["source_ref"],
                        "scope": d["scope"], "scope_policy": d.get("scope_policy"),
                    })
                if decision_drops:
                    pack["limitations"].append(
                        f"task decisions hidden by source provenance: "
                        f"{'; '.join(decision_drops[:5])}"
                    )
                allowed_evidence = {link["evidence_ref"] for link in links
                                      if link.get("evidence_ref")}
                task_block["evidence"] = sorted(
                    e for e in self.graph.evidence_for_task(project_id, task_id, role=role)
                    if e in allowed_evidence
                )
                next_step_memory_ids = {
                    link["memory_id"] for link in links
                    if link["memory_kind"] == "next_step"
                }
                task_block["next_steps"] = [
                    {"memory_id": link["memory_id"], "title": link["memory_title"],
                     "fact": link["memory_fact"], "source_ref": link["memory_source_ref"],
                     "role": link["role"]}
                    for link in links if link["memory_id"] in next_step_memory_ids
                ]
            pack["task"] = task_block
            if task_id is None:
                pack["limitations"].append("role provided without task_id; no task-scoped links applied")

        # Factory-scope rows are gated by their scope_policy; without a
        # policy they would never have landed in the table.  Source
        # provenance applies the same way — the scope_policy is a
        # reason, not a filesystem grant.
        if include_factory:
            factory_rows = self.factory_memory.visible_to(project_id)
            factory_dropped = 0

            def _factory_pass(m: dict[str, Any]) -> bool:
                nonlocal factory_dropped
                ok, _ = self._source_ok(root, "factory", m["source_ref"])
                if not ok:
                    factory_dropped += 1
                return ok

            pack["factory"] = {
                "constraints": [
                    {"title": m["title"], "fact": m["fact"],
                     "source_ref": m["source_ref"], "policy": m.get("scope_policy")}
                    for m in factory_rows if m["kind"] == "constraint" and _factory_pass(m)
                ][-10:],
                "decisions": [
                    {"memory_id": m["memory_id"], "title": m["title"],
                     "fact": m["fact"], "source_ref": m["source_ref"],
                     "policy": m.get("scope_policy")}
                    for m in factory_rows if m["kind"] == "decision" and _factory_pass(m)
                ][-10:],
                "next_steps": [
                    {"memory_id": m["memory_id"], "title": m["title"],
                     "fact": m["fact"], "source_ref": m["source_ref"],
                     "policy": m.get("scope_policy")}
                    for m in factory_rows if m["kind"] == "next_step" and _factory_pass(m)
                ][-10:],
            }
            if factory_dropped:
                pack["limitations"].append(
                    f"factory rows hidden by source provenance: {factory_dropped}"
                )

        # Codex blocker 4: budget must bound the FULL delivered content.
        # Trim the pack itself (what the caller sees as JSON) and
        # re-render after each step, so JSON and rendered stay in sync.
        rendered = self.render(pack)
        if len(rendered) > budget:
            pack["omitted"].append("snippets/wider context exceeded budget; call again with a higher budget")
            if "snippets" in pack:
                pack["snippets"] = pack["snippets"][:1]
            if "wider_files" in pack:
                pack.pop("wider_files")
            rendered = self.render(pack)
        if len(rendered) > budget:
            pack["snippets"] = []
            if pack.get("factory"):
                pack["omitted"].append("factory decisions/next_steps trimmed by budget")
                pack["factory"]["decisions"] = pack["factory"]["decisions"][-3:]
                pack["factory"]["next_steps"] = pack["factory"]["next_steps"][-3:]
            rendered = self.render(pack)
        if len(rendered) > budget:
            if pack.get("task"):
                pack["omitted"].append("task evidence/links trimmed by budget")
                pack["task"]["evidence"] = pack["task"]["evidence"][:10]
                pack["task"]["links"] = pack["task"]["links"][:10]
            rendered = self.render(pack)
        if len(rendered) > budget:
            if pack.get("factory"):
                pack["omitted"].append("factory section dropped by budget")
                pack.pop("factory")
            rendered = self.render(pack)
        # Codex final blocker: after task.links memory_fact strings
        # were kept, drop them in sync so the JSON view does not carry
        # content the rendered view dropped.
        if len(rendered) > budget and pack.get("task"):
            pack["omitted"].append("task block dropped by budget")
            pack["task"] = {"task_id": pack["task"].get("task_id"),
                             "role": pack["task"].get("role"),
                             "links": [], "decisions": [], "evidence": [], "next_steps": []}
            rendered = self.render(pack)
        # Fail closed: if the caller opted into the new addressed /
        # factory modes and the pack still exceeds the budget after
        # every trim step, raise a ValueError. We refuse to ship a pack
        # whose rendered length exceeds a budget the caller set.
        if len(rendered) > budget and (task_id is not None or role is not None or include_factory):
            raise ValueError(
                f"addressed/factory pack cannot be bounded by budget={budget} "
                f"after full trim (rendered={len(rendered)}); raise the budget "
                f"or shrink linked facts"
            )
        pack["rendered_chars"] = len(rendered)
        pack["expansion_available"] = bool(pack["omitted"] or level != "L3")
        pack["rendered"] = rendered
        return pack

    def _checkpoint_binds_task(self, cp: dict[str, Any], task_id: str,
                                 project_root: Path) -> tuple[bool, str]:
        """Addressed-context checkpoint guard.

        Returns (ok, reason).  "ok" requires verified=1, state is a
        dict with a matching task_id, and source_ref passes
        _source_ok against the project root.
        """
        if int(cp.get("verified", 0)) != 1:
            return False, "checkpoint is not verified"
        state = cp.get("state")
        if not isinstance(state, dict):
            return False, "checkpoint state is not a mapping"
        if state.get("task_id") != task_id:
            return False, (
                f"checkpoint state.task_id={state.get('task_id')!r} "
                f"does not bind to task {task_id!r}"
            )
        ok, why = self._source_ok(project_root, "project",
                                    cp.get("source_ref", ""))
        if not ok:
            return False, f"checkpoint source_ref: {why}"
        return True, ""

    def _memory_verified(self, memory_id: str) -> bool:
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT verified FROM memory WHERE memory_id = ?", (memory_id,)
            ).fetchone()
        return bool(row) and int(row["verified"]) == 1

    # Source provenance check for a memory row's source_ref. Returns
    # (ok, reason). "ok" means the ref is safe to render in an addressed
    # task block or in the factory block: path resolves to a file
    # (is_file()), is not a known secret or DB file, is not matched by
    # the project's deny_patterns, and lives under the project's
    # registered root — or, for scope='factory', under the explicitly
    # registered __factory__ root in ProjectRegistry if that project
    # exists.  Codex `20261127T125411Z` + `20261127T125658Z`.
    _SECRET_PATH_MARKERS = (
        ".env", "/secret", "/.ssh/", "id_rsa", "id_ed25519", "cookie",
        "password", "credentials",
    )
    _DB_SUFFIXES = (".db", ".sqlite", ".sqlite3")

    def _factory_root(self) -> Path | None:
        """Explicit __factory__ root iff registered via ProjectRegistry."""
        from .store import FACTORY_SCOPE_PROJECT_ID
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT root_path FROM projects WHERE project_id = ?",
                (FACTORY_SCOPE_PROJECT_ID,),
            ).fetchone()
        if not row:
            return None
        return Path(row["root_path"]).resolve()

    @staticmethod
    def _denied(resolved: Path, project_root: Path,
                 deny_patterns: list[str]) -> bool:
        """Return True if the resolved path matches any project deny
        pattern (fnmatch against the path relative to the registered
        root)."""
        import fnmatch
        try:
            rel = resolved.relative_to(project_root)
        except ValueError:
            return False
        rel_str = str(rel).replace("\\", "/")
        for pat in deny_patterns or ():
            if fnmatch.fnmatchcase(rel_str, pat):
                return True
            if fnmatch.fnmatchcase(resolved.name, pat):
                return True
        return False

    def _source_ok(self, project_root: Path, memory_scope: str,
                    source_ref: str) -> tuple[bool, str]:
        ref = (source_ref or "").strip()
        if not ref:
            return False, "empty source_ref"
        low = ref.lower()
        if any(m in low for m in self._SECRET_PATH_MARKERS):
            return False, "source_ref looks like a secret path"
        candidate = ref.split(":", 1)[0]
        cand_low = candidate.lower()
        if any(cand_low.endswith(s) for s in self._DB_SUFFIXES):
            return False, "db files are not a readable source for context"
        path = Path(candidate)
        if path.is_absolute():
            resolved = path.resolve(strict=False)
        else:
            resolved = (project_root / path).resolve(strict=False)
        if not resolved.is_file():
            return False, "source_ref does not resolve to a readable file"
        # Project deny patterns: if the ref resolves under the project
        # root but matches a deny pattern, refuse.
        try:
            project_row = self.registry.get(self._project_id_for(project_root))
            deny = json.loads(project_row.get("deny_patterns") or "[]")
        except Exception:
            deny = []
        if self._denied(resolved, project_root, deny):
            return False, "source_ref matches project deny pattern"
        try:
            resolved.relative_to(project_root)
            return True, ""
        except ValueError:
            pass
        if memory_scope == "factory":
            # Explicit opt-in: only when the owner has registered a
            # dedicated __factory__ project root in ProjectRegistry
            # does a factory-scope row get to live outside the active
            # project's tree.  Never inferred from HOME or the runtime
            # root.
            factory_root = self._factory_root()
            if factory_root is not None:
                try:
                    resolved.relative_to(factory_root)
                    return True, ""
                except ValueError:
                    return False, "factory source_ref outside registered __factory__ root"
            return False, "factory source_ref outside project root and no __factory__ root registered"
        return False, "source_ref outside registered project root"

    def _project_id_for(self, project_root: Path) -> str:
        """Reverse-lookup of a project_id by its registered root."""
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT project_id FROM projects WHERE root_path = ?",
                (str(project_root),),
            ).fetchone()
        if not row:
            raise LookupError(f"no project registered at {project_root}")
        return row["project_id"]

    @staticmethod
    def render(pack: dict[str, Any]) -> str:
        lines = [
            f"SMART CONTEXT PACK {pack['pack_id']}",
            f"LEVEL: {pack['level']}  STATUS: {pack['status']}",
            f"GOAL: {pack['goal']}",
            "CONSTRAINTS:",
        ]
        lines.extend(f"  - {c}" for c in pack["constraints"])
        lines.append("EXACT LOCATIONS:")
        for loc in pack["locations"]:
            lines.append(f"  - {loc['symbol_id']} at {loc['file_path']}:{loc['line']}-{loc['end_line']}")
        if pack.get("dependencies"):
            lines.append("DIRECT DEPENDENCIES (confirmed):")
            for dep in pack["dependencies"]["uses"]:
                lines.append(f"  uses -> {dep['dst_symbol_id']} [{dep['kind']}]")
            for dep in pack["dependencies"]["used_by"]:
                lines.append(f"  used by <- {dep['src_symbol_id']} [{dep['kind']}]")
        if pack["tests"]:
            lines.append("RELATED TESTS (confirmed links):")
            for t in pack["tests"]:
                lines.append(f"  - {t['test_file']} [{t['evidence']}]")
        if pack["snippets"]:
            lines.append("CODE SNIPPETS (verbatim):")
            for s in pack["snippets"]:
                lines.append(f"--- {s['symbol_id']} {s['file']}:{s['lines']}")
                lines.append(s["code"])
        if pack["test_results"]:
            lines.append("PREVIOUS VERIFICATION RESULTS:")
            for t in pack["test_results"]:
                lines.append(f"  - {t['title']}: {t['fact']} [{t['source_ref']}]")
        if pack["checkpoint"]:
            cp = pack["checkpoint"]
            lines.append(f"LAST CONFIRMED CHECKPOINT: {cp['checkpoint_id']} ({cp['label']}) [{cp['source_ref']}]")
        if pack["next_step"]:
            lines.append(f"NEXT STEP: {pack['next_step']['title']}: {pack['next_step']['fact']} "
                         f"[{pack['next_step']['source_ref']}]")
        task = pack.get("task")
        if task:
            lines.append(
                f"ADDRESSED TASK: task_id={task.get('task_id')} role={task.get('role')}"
            )
            for d in task.get("decisions", []):
                lines.append(f"  decision: {d['title']}: {d['fact']} [{d['source_ref']}]")
            for n in task.get("next_steps", []):
                lines.append(
                    f"  next ({n.get('role') or '*'}): {n['title']}: {n['fact']} "
                    f"[{n['source_ref']}]"
                )
            for e in task.get("evidence", []):
                lines.append(f"  evidence: {e}")
        factory = pack.get("factory")
        if factory:
            lines.append("FACTORY SCOPE (opt-in, verified only):")
            for c in factory.get("constraints", []):
                lines.append(
                    f"  constraint: {c['title']}: {c['fact']} "
                    f"[{c['source_ref']}] <{c.get('policy')}>"
                )
            for d in factory.get("decisions", []):
                lines.append(
                    f"  decision: {d['title']}: {d['fact']} "
                    f"[{d['source_ref']}] <{d.get('policy')}>"
                )
            for n in factory.get("next_steps", []):
                lines.append(
                    f"  next: {n['title']}: {n['fact']} "
                    f"[{n['source_ref']}] <{n.get('policy')}>"
                )
        if pack["limitations"]:
            lines.append("LIMITATIONS / UNKNOWN:")
            for item in pack["limitations"]:
                lines.append(f"  - {item}")
        for item in pack["omitted"]:
            lines.append(f"OMITTED: {item}")
        return "\n".join(lines)
