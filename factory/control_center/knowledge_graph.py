"""Factory knowledge graph (ТЗ «Память, граф знаний и протокол», экран «Мозг»).

Two tables in the same factory.db — kg_nodes and kg_edges — filled only from the
event log (table events) by an idempotent ingest with an event_id cursor, plus the
records the events point at (director-activity/*.json, artifacts, chat attachments,
owner decisions). Nothing is entered by hand. Re-running ingest never duplicates:
nodes are keyed by stable ids, edges by (src, dst, type, ref), and the cursor moves
in the same transaction as the writes.

Node types: project, task, requirement, step, model, file, source, error, decision.
Decision statuses: действует / историческое / заменено / предложение.
Between projects: edge «uses_same» (ref = model | file | source | decision) when two
projects use the same model, file (by sha256), source (url) or decision.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from itertools import combinations
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS kg_nodes (
    id         TEXT PRIMARY KEY,
    type       TEXT NOT NULL,
    label      TEXT NOT NULL,
    project_id TEXT,
    ref        TEXT,
    status     TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    props      TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS kg_nodes_project ON kg_nodes(project_id, type);
CREATE INDEX IF NOT EXISTS kg_nodes_type ON kg_nodes(type);
CREATE TABLE IF NOT EXISTS kg_edges (
    src        TEXT NOT NULL,
    dst        TEXT NOT NULL,
    type       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    ref        TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (src, dst, type, ref)
);
CREATE INDEX IF NOT EXISTS kg_edges_dst ON kg_edges(dst);
CREATE TABLE IF NOT EXISTS kg_usage (
    key        TEXT NOT NULL,
    project_id TEXT NOT NULL,
    node_id    TEXT NOT NULL,
    PRIMARY KEY (key, project_id, node_id)
);
CREATE TABLE IF NOT EXISTS kg_cursor (
    name     TEXT PRIMARY KEY,
    position INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS kg_log (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    at         TEXT NOT NULL,
    action     TEXT NOT NULL,
    item       TEXT NOT NULL,
    type       TEXT,
    label      TEXT,
    project_id TEXT,
    event_id   INTEGER
);
"""
FTS = "CREATE VIRTUAL TABLE IF NOT EXISTS kg_fts USING fts5(id UNINDEXED, label, body, tokenize='unicode61 remove_diacritics 2')"

TYPES = ("project", "task", "requirement", "step", "model", "file", "source", "error", "decision")
DECISION_STATUSES = ("действует", "историческое", "заменено", "предложение")
SHARED = ("model", "file", "source", "decision")
STATUS_RU = {"RUNNING": "выполняется", "COMPLETED": "готово", "STOPPED": "остановлено", "AWAITING_OWNER": "ждёт владельца",
             "DONE": "готово", "WAITING": "ждёт", "BLOCKED": "остановлено"}
_LOCK = threading.Lock()


def _json(text):
    try:
        value = json.loads(text or "{}")
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def _norm(text):
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()[:300]


def _sha_file(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _conversations(conn, conversation_id=None):
    """chat_conversations rows; project_id is a later column (owner_workspace) and may be absent."""
    columns = {r[1] for r in conn.execute("PRAGMA table_info(chat_conversations)")}
    sql = ("SELECT conversation_id, title, " + ("project_id" if "project_id" in columns else "NULL AS project_id") +
           " FROM chat_conversations" + (" WHERE conversation_id=?" if conversation_id else ""))
    return conn.execute(sql, (conversation_id,) if conversation_id else ()).fetchall()


def ensure_schema(conn):
    conn.executescript(SCHEMA)
    try:
        conn.execute(FTS)
        return True
    except sqlite3.OperationalError:  # SQLite without FTS5: search falls back to LIKE
        return False


def _has_fts(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name='kg_fts'").fetchone() is not None


class _Ingest:
    def __init__(self, service, conn):
        self.service, self.conn = service, conn
        self.root = Path(service.root)
        self.fts = _has_fts(conn)
        self.event_id = None
        self.touched_tasks = set()
        self.plan_steps = {}
        self.conv_project = {}
        self.conv_title = {}
        for row in _conversations(conn):
            self.conv_project[row["conversation_id"]] = row["project_id"] or row["conversation_id"]
            self.conv_title[row["conversation_id"]] = row["title"]
        self.activity = {}
        self.has_attachments = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_attachments'").fetchone() is not None

    # --- primitives -------------------------------------------------------------
    def log(self, at, action, item, type_=None, label=None, project_id=None):
        self.conn.execute("INSERT INTO kg_log(at, action, item, type, label, project_id, event_id) VALUES (?,?,?,?,?,?,?)",
                          (at, action, item, type_, (label or "")[:200], project_id, self.event_id))

    def node(self, nid, type_, label, at, *, project_id=None, ref=None, status=None, props=None, body=None):
        row = self.conn.execute("SELECT label, status, props, project_id, ref FROM kg_nodes WHERE id=?", (nid,)).fetchone()
        label = str(label if label is not None else nid).strip()[:300] or nid
        if row is None:
            self.conn.execute("INSERT INTO kg_nodes(id, type, label, project_id, ref, status, created_at, updated_at, props) "
                              "VALUES (?,?,?,?,?,?,?,?,?)", (nid, type_, label, project_id, ref, status, at, at,
                                                             json.dumps(props or {}, ensure_ascii=False)))
            self.log(at, "node.created", nid, type_, label, project_id)
            self._fts(nid, label, body)
            return
        old = _json(row["props"])
        merged = dict(old, **{k: v for k, v in (props or {}).items() if v is not None})
        new = (label if label != nid else row["label"], status or row["status"], json.dumps(merged, ensure_ascii=False),
               row["project_id"] or project_id, ref or row["ref"])
        if new != (row["label"], row["status"], row["props"], row["project_id"], row["ref"]):
            self.conn.execute("UPDATE kg_nodes SET label=?, status=?, props=?, project_id=?, ref=?, updated_at=? WHERE id=?",
                              new + (at, nid))
            if new[1] != row["status"]:
                self.log(at, "node.status", nid, type_, new[0] + " → " + str(new[1]), new[3])
            if new[0] != row["label"] or body:
                self._fts(nid, new[0], body)

    def _fts(self, nid, label, body):
        if not self.fts:
            return
        if body is None:
            old = self.conn.execute("SELECT body FROM kg_fts WHERE id=?", (nid,)).fetchone()
            body = old["body"] if old else ""
        self.conn.execute("DELETE FROM kg_fts WHERE id=?", (nid,))
        self.conn.execute("INSERT INTO kg_fts(id, label, body) VALUES (?,?,?)", (nid, label, str(body or "")[:4000]))

    def edge(self, src, dst, type_, at, ref=""):
        if not src or not dst or src == dst:
            return
        cur = self.conn.execute("INSERT OR IGNORE INTO kg_edges(src, dst, type, created_at, ref) VALUES (?,?,?,?,?)",
                                (src, dst, type_, at, ref or ""))
        if cur.rowcount:
            pid = self.conn.execute("SELECT project_id FROM kg_nodes WHERE id=?", (src,)).fetchone()
            self.log(at, "edge.created", src + " → " + dst, type_, ref, pid["project_id"] if pid else None)

    def use(self, key, project_id, node_id):
        if project_id and key:
            self.conn.execute("INSERT OR IGNORE INTO kg_usage(key, project_id, node_id) VALUES (?,?,?)", (key, project_id, node_id))

    def status(self, nid, status, at):
        row = self.conn.execute("SELECT type, label, project_id, status FROM kg_nodes WHERE id=?", (nid,)).fetchone()
        if row and row["status"] != status:
            self.conn.execute("UPDATE kg_nodes SET status=?, updated_at=? WHERE id=?", (status, at, nid))
            self.log(at, "node.status", nid, row["type"], row["label"] + " → " + status, row["project_id"])

    # --- entities -----------------------------------------------------------------
    def project(self, conversation_id, at):
        if not conversation_id:
            return None
        pid = self.conv_project.get(conversation_id, conversation_id)
        title = (self.conv_title.get(conversation_id) or conversation_id).replace("ИИ-директор — ", "")
        nid = "project:" + pid
        exists = self.conn.execute("SELECT props FROM kg_nodes WHERE id=?", (nid,)).fetchone()
        convs = sorted(set(_json(exists["props"]).get("conversation_ids", []) if exists else []) | {conversation_id})
        self.node(nid, "project", title, at, project_id=pid, ref=conversation_id, props={"conversation_ids": convs})
        return pid

    def activity_record(self, task_id):
        if task_id not in self.activity:
            try:
                self.activity[task_id] = json.loads((self.root / "director-activity" / (task_id + ".json")).read_text())
            except (OSError, ValueError):
                self.activity[task_id] = None
        return self.activity[task_id]

    def task(self, task_id, detail, at):
        nid = "task:" + task_id
        row = self.conn.execute("SELECT project_id FROM kg_nodes WHERE id=?", (nid,)).fetchone()
        self.touched_tasks.add(task_id)
        if row is not None:
            return nid, row["project_id"]
        record = self.activity_record(task_id) or {}
        message_id = detail.get("message_id") or (task_id[len("director-"):] if task_id.startswith("director-msg-") else None)
        owner = None
        if message_id:
            owner = self.conn.execute("SELECT conversation_id, text, created_at FROM chat_messages WHERE message_id=?",
                                      (message_id,)).fetchone()
        conversation = record.get("conversation_id") or (owner["conversation_id"] if owner else None) or detail.get("conversation_id")
        pid = self.project(conversation, at)
        text = (owner["text"] if owner else None) or record.get("title") or detail.get("question") or task_id
        self.node(nid, "task", record.get("title") or text[:120], at, project_id=pid, ref=task_id, status="RUNNING",
                  props={"conversation_id": conversation, "message_id": message_id}, body=text)
        if pid:
            self.edge("project:" + pid, nid, "contains", at)
        if owner or record.get("title") or detail.get("question"):
            rid = "requirement:" + (message_id or task_id)
            self.node(rid, "requirement", text[:200], (owner["created_at"] if owner else at), project_id=pid,
                      ref=message_id, status="действует", props={"author": "owner"}, body=text)
            self.edge(nid, rid, "requires", at)
            if message_id and self.has_attachments:
                for att in self.conn.execute("SELECT * FROM chat_attachments WHERE message_id=?", (message_id,)).fetchall():
                    self.attachment(att, rid)
        return nid, pid

    def attachment(self, att, owner_node=None):
        pid = self.project(att["conversation_id"], att["created_at"])
        fid = "file:" + att["attachment_id"]
        self.node(fid, "file", att["name"], att["created_at"], project_id=pid, ref="chat-attachment:" + att["attachment_id"],
                  props={"mime_type": att["mime_type"], "size_bytes": att["size_bytes"], "sha256": att["sha256"],
                         "message_id": att["message_id"]})
        req = owner_node or ("requirement:" + att["message_id"])
        if self.conn.execute("SELECT 1 FROM kg_nodes WHERE id=?", (req,)).fetchone():
            self.edge(req, fid, "attached", att["created_at"])
        elif pid:
            self.edge("project:" + pid, fid, "contains", att["created_at"])
        self.use("file:" + att["sha256"], pid, fid)

    def step_for(self, task_id, step_id=None, role=None, at=None, pid=None):
        """Plan step by id (with -retry suffixes), else a service step per role (director, reviewers, council)."""
        if task_id not in self.plan_steps:
            self.plan_steps[task_id] = [r["id"][len("step:" + task_id + "."):] for r in self.conn.execute(
                "SELECT id FROM kg_nodes WHERE type='step' AND id LIKE ? AND id NOT LIKE ?",
                ("step:" + task_id + ".%", "step:" + task_id + ".@%"))]
        if step_id:
            base = next((k for k in sorted(self.plan_steps[task_id], key=len, reverse=True)
                         if step_id == k or str(step_id).startswith(k + "-")), None)
            if base:
                return "step:" + task_id + "." + base
        name = role or (re.sub(r"-\d+.*$", "", str(step_id)) if step_id else None)
        if not name:
            return None
        sid = "step:" + task_id + ".@" + name
        if not self.conn.execute("SELECT 1 FROM kg_nodes WHERE id=?", (sid,)).fetchone():
            self.node(sid, "step", name, at, project_id=pid, ref=task_id, status="DONE", props={"role": name, "service": True})
            self.edge("task:" + task_id, sid, "contains", at)
        return sid

    def running_step(self, task_id, hint=None):
        rows = self.conn.execute("SELECT id, props FROM kg_nodes WHERE type='step' AND status='RUNNING' AND id LIKE ? "
                                 "AND id NOT LIKE ? ORDER BY updated_at DESC", ("step:" + task_id + ".%", "step:" + task_id + ".@%")).fetchall()
        if hint:
            for r in rows:
                if re.search(hint, (r["id"] + " " + json.dumps(_json(r["props"]), ensure_ascii=False)).lower()):
                    return r["id"]
        return rows[0]["id"] if rows else None

    def last_done_step(self, task_id):
        row = self.conn.execute("SELECT id FROM kg_nodes WHERE type='step' AND status='DONE' AND id LIKE ? AND id NOT LIKE ? "
                                "ORDER BY updated_at DESC, id DESC", ("step:" + task_id + ".%", "step:" + task_id + ".@%")).fetchone()
        return row["id"] if row else None

    def model(self, name, at, step_id, pid, edge_type="performed"):
        if not name:
            return
        mid = "model:" + str(name)
        self.node(mid, "model", str(name), at, props={"provider": str(name).split("/")[0]})
        if step_id:
            self.edge(step_id, mid, edge_type, at)
        if edge_type == "performed":
            self.use(mid, pid, mid)

    def decision(self, nid, label, at, pid, status, source, task_node=None, key=None, props=None, body=None):
        self.node(nid, "decision", label, at, project_id=pid, ref=source, status=status,
                  props=dict(props or {}, source=source), body=body or label)
        self.status(nid, status, at)
        if task_node:
            self.edge(task_node, nid, "decided", at)
        elif pid:
            self.edge("project:" + pid, nid, "rule", at)
        self.use("decision:" + _norm(key or label), pid, nid)

    # --- events -------------------------------------------------------------------
    def event(self, row):
        self.event_id = row["event_id"]
        kind, task_id, at = row["event_type"], row["task_id"], row["timestamp"]
        if not task_id:
            return
        d = _json(row["detail"])
        tnode, pid = self.task(task_id, d, at)
        if kind == "director.plan.ready":
            steps = d.get("steps") or []
            for st in steps:
                sid = "step:" + task_id + "." + st["id"]
                self.node(sid, "step", st.get("role") or st["id"], at, project_id=pid, ref=task_id, status="WAITING",
                          props={"role": st.get("role"), "factory_role": st.get("factory_role"),
                                 "depends_on": st.get("depends_on") or [], "director_models": st.get("models") or []},
                          body=st.get("instruction"))
                self.edge(tnode, sid, "contains", at)
            for st in steps:
                for dep in st.get("depends_on") or []:
                    self.edge("step:" + task_id + "." + dep, "step:" + task_id + "." + st["id"], "depends_on", at)
            self.plan_steps.pop(task_id, None)
            plan_id = "decision:plan:" + task_id + ":" + str(row["event_id"])
            previous = self.conn.execute("SELECT id FROM kg_nodes WHERE type='decision' AND id LIKE ? AND status='действует'",
                                         ("decision:plan:" + task_id + ":%",)).fetchall()
            for old in previous:
                self.status(old["id"], "заменено", at)
            self.decision(plan_id, "План принят: " + str(len(steps)) + " шаг(ов) — " + "; ".join(str(s.get("role")) for s in steps)[:200],
                          at, pid, "действует", "director.plan.ready", tnode, key="plan:" + task_id + ":" + str(row["event_id"]))
            for old in previous:
                self.edge(plan_id, old["id"], "replaces", at)
            self.status(tnode, "RUNNING", at)
        elif kind == "director.step.started":
            sid = self.step_for(task_id, d.get("step_id"), d.get("role"), at, pid)
            if sid:
                self.status(sid, "RUNNING", at)
        elif kind in ("director.step.completed", "director.step.restored"):
            sid = self.step_for(task_id, d.get("step_id"), d.get("role"), at, pid)
            if sid:
                self.status(sid, "DONE", at)
                self.model(d.get("model"), at, sid, pid)
        elif kind == "director.model.selected":
            sid = self.step_for(task_id, d.get("step_id"), d.get("role"), at, pid)
            if sid:
                self.node(sid, "step", None, at, props={"selection_source": d.get("selection_source"),
                                                        "selection_reason": str(d.get("reason") or "")[:300]})
        elif kind == "director.model.responded":
            sid = self.step_for(task_id, d.get("step_id"), d.get("role"), at, pid)
            self.model(d.get("served_model") or d.get("requested_model") or d.get("model"), at, sid, pid)
        elif kind == "director.executor.reassigned":
            sid = self.step_for(task_id, d.get("step_id"), d.get("role"), at, pid)
            if sid:
                self.node(sid, "step", None, at, props={"replaced": True})
                self.model(d.get("model"), at, sid, pid, "reassigned_to")
        elif kind in ("director.model.unavailable", "director.model.below_floor"):
            sid = self.step_for(task_id, d.get("step_id"), d.get("role"), at, pid) or tnode
            why = d.get("reason") or d.get("finish_reason") or d.get("http_status") or "сбой"
            eid = "error:" + str(row["event_id"])
            label = ("Ниже планки роли: " if kind.endswith("below_floor") else "Сбой модели ") + str(d.get("model")) + ": " + str(why)
            self.node(eid, "error", label, at, project_id=pid, ref="event:" + str(row["event_id"]), status="ошибка",
                      props={"model": d.get("model"), "reason": str(why)[:300], "event_type": kind})
            self.edge(eid, sid, "failed_at", at)
            self.model(d.get("model"), at, eid, pid, "of_model")
        elif kind == "chat.director.blocked":
            eid = "error:" + str(row["event_id"])
            self.node(eid, "error", "Задача остановлена: " + str(d.get("reason"))[:200], at, project_id=pid,
                      ref="event:" + str(row["event_id"]), status="ошибка", props={"event_type": kind},
                      body=str(d.get("reason")))
            sid = self.running_step(task_id)
            self.edge(eid, sid or tnode, "failed_at", at)
            if sid:
                self.edge(eid, tnode, "stopped", at)
            self.status(tnode, "STOPPED", at)
            for st in self.conn.execute("SELECT id FROM kg_nodes WHERE type='step' AND id LIKE ? AND status IN ('RUNNING','WAITING')",
                                        ("step:" + task_id + ".%",)).fetchall():
                self.status(st["id"], "STOPPED", at)
        elif kind in ("director.review.escalated", "director.plan.escalated", "director.review.owner_pending"):
            self.status(tnode, "AWAITING_OWNER", at)
        elif kind in ("chat.director.result_ready", "chat.director.assignments_ready"):
            self.status(tnode, "COMPLETED", at)
            folder = self.root / "artifacts" / task_id
            evidence = d.get("evidence")
            result = (Path(evidence).parent if evidence else folder) / "result.md"
            if not result.exists():
                result = folder / "result.md"
            fid = "file:" + task_id + "/result.md"
            sha = _sha_file(result) if result.exists() else None
            self.node(fid, "file", "Итоговый ответ (result.md)", at, project_id=pid,
                      ref=str(result) if result.exists() else "chat:" + str(d.get("reply_id")),
                      props={"sha256": sha, "reply_id": d.get("reply_id"), "kind": "result"})
            self.edge(self.last_done_step(task_id) or tnode, fid, "created", at)
            if sha:
                self.use("file:" + sha, pid, fid)
        elif kind == "director.image.generated":
            name = d.get("filename") or (str(d.get("artifact_id")) + ".img")
            fid = "file:" + task_id + "/" + name
            path = self.root / "artifacts" / task_id / name
            sid = self.running_step(task_id, r"image|icon|logo|art|картин|значок|логот|иллюстр")
            self.node(fid, "file", name + " · " + str(d.get("model")), at, project_id=pid,
                      ref=str(path) if path.exists() else "generated-image:" + task_id + ":" + str(d.get("artifact_id")),
                      props={"sha256": d.get("sha256"), "mime_type": d.get("mime_type"), "model": d.get("model"),
                             "size_bytes": d.get("size_bytes"), "cost_usd": (d.get("usage") or {}).get("cost"), "kind": "image"})
            self.edge(sid or tnode, fid, "created", at)
            self.model(d.get("model"), at, sid or self.step_for(task_id, None, "image-producer", at, pid), pid)
            if d.get("sha256"):
                self.use("file:" + d["sha256"], pid, fid)
        elif kind in ("director.tool.completed", "director.tool.reused") and d.get("action") == "read" and d.get("ok") is not False:
            self.source(task_id, d, at, pid, tnode)
        elif kind == "council.convened":
            self.node(tnode, "task", "Совет: " + str(d.get("question"))[:150], at,
                      props={"council": True, "question": d.get("question")}, body=d.get("question"))
        elif kind == "council.member.answered":
            if not d.get("error"):
                self.model(d.get("model"), at, self.step_for(task_id, None, "council-member", at, pid), pid)
        elif kind == "council.decided":
            q = str(_json(self.conn.execute("SELECT props FROM kg_nodes WHERE id=?", (tnode,)).fetchone()["props"]).get("question") or "")
            self.model(d.get("judge"), at, self.step_for(task_id, None, "judge", at, pid), pid)
            prior = self.conn.execute("SELECT id FROM kg_nodes WHERE type='decision' AND project_id IS ? AND status='действует' "
                                      "AND json_extract(props, '$.question')=?", (pid, q)).fetchall() if q else []
            nid = "decision:council:" + str(row["event_id"])
            for old in prior:
                self.status(old["id"], "заменено", at)
                self.edge(nid, old["id"], "replaces", at)
            self.decision(nid, "Совет решил: " + str(d.get("decision"))[:200], at, pid, "действует", "council.decided", tnode,
                          key="council:" + _norm(d.get("decision")),
                          props={"question": q, "judge": d.get("judge"), "tally": d.get("tally"), "cost_usd": d.get("cost_usd")},
                          body=q + " — " + str(d.get("decision")))
            self.status(tnode, "COMPLETED", at)

    def source(self, task_id, d, at, pid, tnode):
        try:
            tool = json.loads((self.root / "artifacts" / task_id / (str(d.get("tool_id")) + ".json")).read_text())
        except (OSError, ValueError):
            return
        action, result = tool.get("action") or {}, tool.get("result") or {}
        url = (result.get("url") if isinstance(result, dict) else None) or (action.get("url") if isinstance(action, dict) else None)
        if not url or not str(url).startswith(("http://", "https://")):
            return
        nid = "source:" + str(url)[:500]
        self.node(nid, "source", str(url)[:300], at, ref=str(url),
                  props={"source_id": result.get("source_id") if isinstance(result, dict) else None,
                         "checked_at": result.get("checked_at") if isinstance(result, dict) else None})
        self.edge(self.running_step(task_id) or tnode, nid, "used_source", at)
        self.use(nid, pid, nid)

    # --- passes over records the events refer to -------------------------------------
    def enrich_tasks(self):
        """Step status, model and cost from director-activity/*.json (the per-task projection of the same events)."""
        from .circuit_activity import boot
        current_boot = boot(self.service)
        live = {r["ref"] for r in self.conn.execute("SELECT ref FROM kg_nodes WHERE type='task' AND status IN ('RUNNING','AWAITING_OWNER')")}
        for task_id in sorted(self.touched_tasks | live):
            self.activity.pop(task_id, None)
            record = self.activity_record(task_id)
            if record and record.get("status") == "RUNNING" and record.get("boot") != current_boot:
                record = dict(record, status="STOPPED", operation="Запуск прерван перезапуском сервера")
            tnode = "task:" + task_id
            row = self.conn.execute("SELECT project_id, updated_at FROM kg_nodes WHERE id=?", (tnode,)).fetchone()
            if not record or row is None:
                continue
            at, pid = record.get("updated_at") or row["updated_at"], row["project_id"]
            self.event_id = None
            status = record.get("status")
            self.node(tnode, "task", record.get("title"), at, status=status,
                      props={"cost_usd": record.get("cost_usd"), "operation": record.get("operation")})
            for st in (record.get("steps") or {}).values():
                sid = "step:" + task_id + "." + st["id"]
                step_status = st.get("status")
                if status not in ("RUNNING", None) and step_status in ("WAITING", "RUNNING"):
                    step_status = "STOPPED"
                self.node(sid, "step", st.get("role") or st["id"], at, project_id=pid, ref=task_id, status=step_status,
                          props={"role": st.get("role"), "factory_role": st.get("factory_role"), "model": st.get("model"),
                                 "cost_usd": st.get("cost_usd"), "calls": st.get("calls"),
                                 "selection_source": st.get("selection_source")})
                self.edge(tnode, sid, "contains", at)
                self.model(st.get("model"), at, sid, pid)
            running = status in ("RUNNING", "AWAITING_OWNER")
            plans = self.conn.execute("SELECT id, status FROM kg_nodes WHERE type='decision' AND id LIKE ? ORDER BY created_at, id",
                                      ("decision:plan:" + task_id + ":%",)).fetchall()
            for plan in plans:
                if plan["status"] == "действует" and not running:
                    self.status(plan["id"], "историческое", at)

    def attachments(self):
        if not self.has_attachments:
            return
        start = self.cursor("chat_attachments")
        rows = self.conn.execute("SELECT rowid AS rid, * FROM chat_attachments WHERE rowid > ? ORDER BY rowid", (start,)).fetchall()
        self.event_id = None
        for att in rows:
            self.attachment(att)
        if rows:
            self.set_cursor("chat_attachments", rows[-1]["rid"])

    def owner_decisions(self):
        """Owner decisions (table owner_decisions) and owner rules written to project memory."""
        self.event_id = None
        status_map = {"PENDING": "предложение", "REJECTED": "историческое", "DISMISSED": "историческое",
                      "SUPERSEDED": "заменено"}
        try:
            rows = self.conn.execute("SELECT * FROM owner_decisions").fetchall()
        except sqlite3.OperationalError:
            rows = []
        for r in rows:
            keys = r.keys()
            task_id = r["task_id"] if "task_id" in keys else None
            tnode, pid = (None, None)
            if task_id and self.conn.execute("SELECT 1 FROM kg_nodes WHERE id=?", ("task:" + task_id,)).fetchone():
                tnode, pid = self.task(task_id, {}, r["created_at"])
            label = r["question"] + (" — " + r["decision_text"] if r["decision_text"] else "")
            self.decision("decision:owner:" + r["decision_id"], label, r["created_at"], pid,
                          status_map.get(str(r["status"]).upper(), "действует"), "owner_decisions", tnode,
                          key=r["decision_id"], props={"author": "owner", "raw_status": r["status"]})
        memory = self.root / "memory"
        if not memory.is_dir():
            return
        projects = {row["project_id"] for row in self.conn.execute("SELECT DISTINCT project_id FROM kg_nodes WHERE type='project'")}
        for folder in sorted(p for p in memory.iterdir() if p.is_dir() and p.name in projects):
            for note in sorted(folder.glob("owner-*.md")):
                try:
                    text = note.read_text(encoding="utf-8")
                except OSError:
                    continue
                lines = [x for x in text.splitlines() if x.strip()]
                title = lines[0].lstrip("# ").strip() if lines else note.stem
                fact = lines[-1] if lines else ""
                stamp = note.stem[len("owner-"):]
                at = (stamp[:4] + "-" + stamp[4:6] + "-" + stamp[6:8] + "T" + stamp[9:11] + ":" + stamp[11:13] + ":"
                      + stamp[13:15] + "+00:00") if len(stamp) >= 15 else "1970-01-01T00:00:00+00:00"
                self.decision("decision:owner-note:" + folder.name + "/" + note.name, title, at, folder.name, "действует",
                              "memory/" + folder.name + "/" + note.name, None, key=fact,
                              props={"author": "owner", "kind": "rule"}, body=fact)

    def uses_same(self):
        rows = self.conn.execute("SELECT key, group_concat(DISTINCT project_id) AS projects FROM kg_usage GROUP BY key "
                                 "HAVING COUNT(DISTINCT project_id) > 1").fetchall()
        self.event_id = None
        for r in rows:
            kind = r["key"].split(":", 1)[0]
            for a, b in combinations(sorted(set(r["projects"].split(","))), 2):
                if self.conn.execute("SELECT 1 FROM kg_nodes WHERE id IN (?, ?) GROUP BY NULL HAVING COUNT(*)=2",
                                     ("project:" + a, "project:" + b)).fetchone():
                    at = self.conn.execute("SELECT max(updated_at) AS at FROM kg_nodes WHERE id IN (?,?)",
                                           ("project:" + a, "project:" + b)).fetchone()["at"]
                    self.edge("project:" + a, "project:" + b, "uses_same", at, kind)

    def cursor(self, name):
        row = self.conn.execute("SELECT position FROM kg_cursor WHERE name=?", (name,)).fetchone()
        return row["position"] if row else 0

    def set_cursor(self, name, position):
        self.conn.execute("INSERT INTO kg_cursor(name, position) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET position=excluded.position",
                          (name, position))


def ingest(service, *, batch=20000):
    """Idempotent: processes events after the stored cursor; returns how many events were read."""
    with _LOCK, service.factory.db.connect() as conn:
        ensure_schema(conn)
        work = _Ingest(service, conn)
        start = work.cursor("events")
        rows = conn.execute("SELECT * FROM events WHERE event_id > ? ORDER BY event_id LIMIT ?", (start, batch)).fetchall()
        for row in rows:
            work.event(row)
        if rows:
            work.set_cursor("events", rows[-1]["event_id"])
        work.enrich_tasks()
        work.attachments()
        work.owner_decisions()
        work.uses_same()
        return {"events": len(rows), "cursor": rows[-1]["event_id"] if rows else start}


# --- read side ---------------------------------------------------------------------------
def _node_out(r):
    out = {"id": r["id"], "type": r["type"], "label": r["label"], "project_id": r["project_id"], "ref": r["ref"],
           "status": r["status"], "created_at": r["created_at"], "updated_at": r["updated_at"], "props": _json(r["props"])}
    return out


def _search_ids(conn, q):
    words = re.findall(r"\w+", str(q or ""), flags=re.UNICODE)[:8]
    if not words:
        return None
    if _has_fts(conn):
        # Crude stemming for Russian endings: «кофейня» also finds «кофейни», «кофейню».
        stems = [w[:-2] if len(w) >= 7 else w[:-1] if len(w) >= 5 else w for w in words]
        expr = " AND ".join('"' + w.replace('"', "") + '"*' for w in stems)
        try:
            return {r["id"] for r in conn.execute("SELECT id FROM kg_fts WHERE kg_fts MATCH ? LIMIT 5000", (expr,))}
        except sqlite3.OperationalError:
            pass
    sql = " AND ".join("lower(label) LIKE ?" for _ in words)
    return {r["id"] for r in conn.execute("SELECT id FROM kg_nodes WHERE " + sql, ["%" + w.lower() + "%" for w in words])}


def project_id_for(conn, conversation_id):
    rows = _conversations(conn, conversation_id)
    return (rows[0]["project_id"] if rows and rows[0]["project_id"] else None) or conversation_id


def where_we_stopped(conn, project_id=None):
    sql = "SELECT * FROM kg_nodes WHERE type='task'" + (" AND project_id=?" if project_id else "") + " ORDER BY updated_at DESC LIMIT 1"
    task = conn.execute(sql, (project_id,) if project_id else ()).fetchone()
    if task is None:
        return {"text": "Нет данных: в графе ещё нет заданий.", "task_id": None}
    steps = conn.execute("SELECT label, status FROM kg_nodes WHERE type='step' AND id LIKE ? AND id NOT LIKE ? ORDER BY created_at, id",
                         ("step:" + task["ref"] + ".%", "step:" + task["ref"] + ".@%")).fetchall()
    done = [s["label"] for s in steps if s["status"] == "DONE"]
    open_ = [s["label"] for s in steps if s["status"] != "DONE"]
    error = conn.execute("SELECT e.label FROM kg_edges x JOIN kg_nodes e ON e.id = x.src WHERE e.type='error' AND "
                         "(x.dst=? OR x.dst LIKE ?) ORDER BY e.created_at DESC LIMIT 1",
                         ("task:" + task["ref"], "step:" + task["ref"] + ".%")).fetchone()
    props = _json(task["props"])
    status = STATUS_RU.get(task["status"], task["status"] or "нет данных")
    text = "Последнее задание «" + task["label"][:120] + "» — " + status + "."
    if done:
        text += " Готово: " + ", ".join(done) + "."
    if open_:
        text += " Не завершено: " + ", ".join(open_) + "."
    if error and task["status"] != "COMPLETED":
        text += " Последняя ошибка: " + error["label"][:200] + "."
    if props.get("cost_usd") is not None:
        text += " Потрачено по заданию: $" + ("%.4f" % float(props["cost_usd"])) + "."
    return {"text": text, "task_id": task["ref"], "task": task["label"], "status": task["status"], "done": done,
            "open": open_, "at": task["updated_at"], "project_id": task["project_id"],
            "last_error": error["label"] if error else None}


def query(service, params, *, limit=3000):
    """GET /api/knowledge-graph → {nodes, edges, counts, recent_changes, where_we_stopped}."""
    ingest(service)
    scope = (params.get("scope") or "project").lower()
    types = [t for t in str(params.get("type") or "").split(",") if t in TYPES]
    try:
        limit = max(1, min(int(params.get("limit") or limit), 10000))
    except ValueError:
        pass
    with service.factory.db.connect() as conn:
        ensure_schema(conn)
        project_id = None
        if scope == "project":
            project_id = project_id_for(conn, params.get("conversation_id") or "director")
            own = {r["id"]: r for r in conn.execute("SELECT * FROM kg_nodes WHERE project_id=?", (project_id,))}
            edge_rows = conn.execute("SELECT * FROM kg_edges WHERE src IN (SELECT id FROM kg_nodes WHERE project_id=?) "
                                     "OR dst IN (SELECT id FROM kg_nodes WHERE project_id=?)", (project_id, project_id)).fetchall()
            extra = {e["src"] for e in edge_rows} | {e["dst"] for e in edge_rows}
            extra -= set(own)
            nodes = dict(own)
            for i in range(0, len(extra), 500):
                chunk = list(extra)[i:i + 500]
                for r in conn.execute("SELECT * FROM kg_nodes WHERE id IN (" + ",".join("?" * len(chunk)) + ")", chunk):
                    nodes[r["id"]] = r
        elif scope == "factory":
            nodes = {r["id"]: r for r in conn.execute("SELECT * FROM kg_nodes")}
            edge_rows = conn.execute("SELECT * FROM kg_edges").fetchall()
        else:
            raise ValueError("scope must be project or factory")
        if types:
            nodes = {k: v for k, v in nodes.items() if v["type"] in types}
        found = _search_ids(conn, params.get("q"))
        if found is not None:
            nodes = {k: v for k, v in nodes.items() if k in found}
        ordered = sorted(nodes.values(), key=lambda r: (r["updated_at"], r["id"]), reverse=True)[:limit]
        keep = {r["id"] for r in ordered}
        edges = [{"src": e["src"], "dst": e["dst"], "type": e["type"], "ref": e["ref"], "created_at": e["created_at"]}
                 for e in edge_rows if e["src"] in keep and e["dst"] in keep]
        counts = {"nodes": len(nodes), "edges": len(edges), "by_type": {}, "edges_by_type": {}}
        for r in nodes.values():
            counts["by_type"][r["type"]] = counts["by_type"].get(r["type"], 0) + 1
        for e in edges:
            counts["edges_by_type"][e["type"]] = counts["edges_by_type"].get(e["type"], 0) + 1
        counts["truncated"] = len(nodes) > len(ordered)
        log_sql = "SELECT * FROM kg_log" + (" WHERE project_id=?" if project_id else "") + " ORDER BY seq DESC LIMIT 40"
        recent = [{"at": r["at"], "action": r["action"], "item": r["item"], "type": r["type"], "label": r["label"],
                   "project_id": r["project_id"], "event_id": r["event_id"]}
                  for r in conn.execute(log_sql, (project_id,) if project_id else ())]
        return {"scope": scope, "project_id": project_id, "nodes": [_node_out(r) for r in ordered], "edges": edges,
                "counts": counts, "recent_changes": recent, "where_we_stopped": where_we_stopped(conn, project_id)}


def stats(service):
    """Node and edge counts by type (for reports)."""
    with service.factory.db.connect() as conn:
        ensure_schema(conn)
        return {"nodes": dict(conn.execute("SELECT type, COUNT(*) FROM kg_nodes GROUP BY type ORDER BY type").fetchall()),
                "edges": dict(conn.execute("SELECT type, COUNT(*) FROM kg_edges GROUP BY type ORDER BY type").fetchall()),
                "decision_status": dict(conn.execute("SELECT status, COUNT(*) FROM kg_nodes WHERE type='decision' GROUP BY status").fetchall()),
                "cursor": conn.execute("SELECT position FROM kg_cursor WHERE name='events'").fetchone()[0]}
