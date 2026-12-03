"""Durable owner decisions about a disputed result; deciding never calls models."""
import hashlib
import json

from ..ids import new_id, utc_now
from .review_contract import blockers_of, advisories_of


def _text(value):
    if isinstance(value, str):
        try:
            obj = json.loads(value)
        except (ValueError, TypeError):
            return value
        if isinstance(obj, dict):
            return str(obj.get("description", obj.get("issue", obj.get("text", value))))
        return value
    return json.dumps(value, ensure_ascii=False, indent=2)


def _chat(conn, conversation, text, source, role="status"):
    mid = new_id("msg")
    now = utc_now()
    conn.execute("INSERT INTO chat_messages (message_id,conversation_id,author,role,text,source_ref,created_at) VALUES (?,?,?,?,?,?,?)",
                 (mid, conversation, "system", role, text, source, now))
    conn.execute("UPDATE chat_conversations SET updated_at=? WHERE conversation_id=?", (now, conversation))
    return mid


def publish(service, conversation, owner_msg, exc):
    stage = "plan" if hasattr(exc, "plan") else "result"
    answer = exc.plan if stage == "plan" else exc.final
    content = _text(answer) if stage == "plan" else answer["result"]
    history = []
    for n, entry in enumerate(exc.history, 1):
        if entry.get("rebuttal"):
            history.append(f"Возражение {n}: {entry['rebuttal']}")
        if entry.get("author_revised"):
            history.append(f"Шаг {n}: автор представил новую версию; выше показана последняя.")
        # A revision that the factory refused via tools.validate is
        # still part of the author's response.  It must be visible to
        # the owner so they can tell the author tried and why the
        # attempt was rejected, instead of only seeing textual
        # rebuttals.
        if entry.get("revised_rejected"):
            history.append(
                f"Шаг {n}: новая версия автора отклонена проверкой "
                f"фабрики: {entry['revised_rejected']}")
        for item in entry.get("dispositions") or []:
            history.append(f"Ответ проверяющего: {item.get('disposition', '')}. {item.get('note', '')}")
    context = {
        "stage": stage, "owner_request": owner_msg["text"], "current_answer": content,
        "reviewer_findings": "\n".join("• " + _text(x) for x in blockers_of(exc.review)),
        "advisories": "\n".join("• " + _text(x["text"]) for x in advisories_of(exc.review)),
        "author_arguments": "\n\n".join(history) or "Автор не представил пригодного возражения.",
        "evidence": _text({"facts": answer.get("facts", []), "calculations": answer.get("calculations", [])}),
        "raw_answer": answer, "raw_review": exc.review, "history": exc.history,
    }
    raw = json.dumps(context, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    source = "director-review:" + owner_msg["message_id"]
    with service.store.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        prior = conn.execute("SELECT decision_id FROM director_review_disputes WHERE owner_message_id=?", (owner_msg["message_id"],)).fetchone()
        if prior:
            return prior["decision_id"]
        decision = service.store.add_decision_in_conn(
            conn, "Принять текущий результат несмотря на замечания проверяющего?", "PENDING", None, source,
            task_title="Спор о плане" if stage == "plan" else "Спор о результате",
            executor=str(answer.get("model") or "Директор фабрики"),
            proposal="Автор и проверяющий не пришли к согласию. Откройте спор и оцените текущую версию.",
            consequences="Принятие сохранит ваше решение отдельно от мнения проверяющего. Новые вызовы моделей и выполнение плана не запускаются.",
            artifacts=[source])
        did = decision["decision_id"]
        conn.execute("INSERT INTO director_review_disputes (decision_id,owner_message_id,conversation_id,context_json,context_sha256) VALUES (?,?,?,?,?)",
                     (did, owner_msg["message_id"], conversation, raw, digest))
        _chat(conn, conversation, "Нужен ваш выбор: автор и проверяющий спорят. Текущий результат и возражения находятся в разделе «Решения».", source)
        service.factory.events.append_with_conn(conn, "director.review.owner_pending", actor="director",
            detail={"decision_id": did, "message_id": owner_msg["message_id"], "stage": stage, "context_sha256": digest})
    return did


def enrich(service, rows):
    with service.store.db.connect() as conn:
        contexts = {r["decision_id"]: json.loads(r["context_json"]) for r in conn.execute("SELECT decision_id,context_json FROM director_review_disputes")}
    return [{**row, **({"review_dispute": contexts[row["decision_id"]]} if row["decision_id"] in contexts else {})} for row in rows]


def decide(service, decision_id, status, decision_text):
    """Return None for unrelated decisions; freeze the first owner decision atomically."""
    with service.store.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        dispute = conn.execute("SELECT * FROM director_review_disputes WHERE decision_id=?", (decision_id,)).fetchone()
        if not dispute:
            return None
        row = conn.execute("SELECT * FROM owner_decisions WHERE decision_id=?", (decision_id,)).fetchone()
        if row["status"] != "PENDING":
            if row["status"] != status:
                raise ValueError("Решение уже принято; повторная противоположная команда не применена.")
            return {**dict(row), "review_dispute": json.loads(dispute["context_json"])}
        context = json.loads(dispute["context_json"])
        note = decision_text or ("Владелец принял текущую версию несмотря на замечания." if status == "APPROVED" else "Владелец не принял текущую версию.")
        conn.execute("UPDATE owner_decisions SET status=?,decision_text=? WHERE decision_id=? AND status='PENDING'", (status, note, decision_id))
        accepted = status == "APPROVED"
        message = "Решение владельца: " + ("принять текущую версию" if accepted else "не принимать текущую версию") + "."
        if accepted:
            message += "\nМнение проверяющего сохранено; автоматической приёмкой это не считается.\n\n" + context["current_answer"]
        if context["stage"] == "plan":
            message += "\nВыполнение плана не запускалось."
        source = "director-review:" + dispute["owner_message_id"]
        reply_id = _chat(conn, dispute["conversation_id"], message, source, "assistant" if accepted else "status")
        service.factory.events.append_with_conn(conn, "director.review.owner_decided", actor="human-owner",
            detail={"decision_id": decision_id, "message_id": dispute["owner_message_id"], "status": status,
                    "reply_id": reply_id, "context_sha256": dispute["context_sha256"], "automatic_review_passed": False})
        updated = dict(conn.execute("SELECT * FROM owner_decisions WHERE decision_id=?", (decision_id,)).fetchone())
        return {**updated, "review_dispute": context}
