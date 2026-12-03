"""Durable, opt-in bridge between task waiting and local agent mail.

Only a queued, unleased task may be parked. The question and task state
are committed together; a reply resumes only its matching parked task.
No model calls or threads are started by this module.
"""
import json
from .ids import new_id, utc_now


class MailTaskBridge:
    def __init__(self, db, events):
        self.db, self.events = db, events

    def ask(self, task_id, *, from_agent, to_agent, question):
        if not all(isinstance(x, str) and x.strip() for x in (task_id, from_agent, to_agent, question)):
            raise ValueError("task, agents and question are required")
        message_id = new_id("msg")
        now = utc_now()
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task is None:
                raise KeyError(task_id)
            if task["status"] not in ("PENDING", "READY", "RETRYING") or task["graph_state"] != "READY" or task["lease_token"] or task["lease_expires_at"]:
                raise ValueError("task is not ready and unleased")
            payload = json.loads(task["payload"])
            if not isinstance(payload, dict) or "_mail_wait" in payload:
                raise ValueError("invalid payload or existing wait")
            payload["_mail_wait"] = message_id
            body = {"question": question, "task_id": task_id}
            conn.execute("INSERT INTO messages (message_id,dedupe_key,correlation_id,from_agent,to_agent,type,body,status,created_at) VALUES (?,?,?,?,?,'QUESTION',?,'SENT',?)", (message_id, message_id, task["correlation_id"], from_agent, to_agent, json.dumps(body, ensure_ascii=False), now))
            conn.execute("UPDATE tasks SET status='WAITING_MAIL',graph_state='PENDING',payload=?,updated_at=?,version=version+1 WHERE task_id=?", (json.dumps(payload, ensure_ascii=False, sort_keys=True), now, task_id))
            self.events.append_with_conn(conn, "mail.sent", correlation_id=task["correlation_id"], task_id=task_id, actor=from_agent, detail={"message_id": message_id,"to":to_agent,"type":"QUESTION"}, evidence_ref=message_id)
            self.events.append_with_conn(conn, "task.mail.waiting", correlation_id=task["correlation_id"], task_id=task_id, actor="mail-task-bridge", detail={"message_id":message_id}, evidence_ref=message_id)
        return message_id

    def resume_answered(self, *, task_ids=None):
        """Recover even after restart; repeated calls do not resume twice."""
        resumed = []
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("SELECT * FROM tasks WHERE status='WAITING_MAIL' AND graph_state='PENDING' AND lease_token IS NULL AND lease_expires_at IS NULL ORDER BY created_at, task_id").fetchall()
            for task in rows:
                if task_ids is not None and task["task_id"] not in task_ids:
                    continue
                try:
                    payload = json.loads(task["payload"])
                    mid = payload.get("_mail_wait")
                    msg = conn.execute("SELECT * FROM messages WHERE message_id=? AND correlation_id=? AND type='QUESTION' AND status='CLOSED'", (mid, task["correlation_id"])).fetchone()
                    if msg is None or msg["reply_body"] is None:
                        continue
                    body = json.loads(msg["body"])
                    reply = json.loads(msg["reply_body"])
                    if not isinstance(body, dict) or body.get("task_id") != task["task_id"] or not isinstance(reply, dict):
                        continue
                except (ValueError, TypeError, AttributeError):
                    continue
                if conn.execute("SELECT 1 FROM task_dependencies d LEFT JOIN tasks p ON p.task_id=d.depends_on WHERE d.task_id=? AND (p.task_id IS NULL OR p.graph_state != 'COMPLETED') LIMIT 1", (task["task_id"],)).fetchone():
                    continue
                del payload["_mail_wait"]
                payload["_mail_reply"] = {"message_id":mid,"body":reply}
                cur = conn.execute("UPDATE tasks SET status='RETRYING',graph_state='READY',payload=?,updated_at=?,version=version+1 WHERE task_id=? AND version=? AND status='WAITING_MAIL'", (json.dumps(payload, ensure_ascii=False, sort_keys=True), utc_now(), task["task_id"], task["version"]))
                if cur.rowcount:
                    self.events.append_with_conn(conn, "task.mail.resumed", correlation_id=task["correlation_id"], task_id=task["task_id"], actor="mail-task-bridge", detail={"message_id":mid}, evidence_ref=mid)
                    resumed.append(task["task_id"])
        return resumed
