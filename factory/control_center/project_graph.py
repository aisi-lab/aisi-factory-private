"""Project knowledge graph for the «Граф» tab: core project, tasks, steps, models,
results and decisions. Read-only projection of activity records and project memory."""
from __future__ import annotations


def build(service, conversation_id):
    from .circuit_activity import records
    conv = next((c for c in service.chat().conversations() if c["conversation_id"] == conversation_id), {})
    nodes, edges, seen = [], [], set()

    def node(nid, kind, label, **extra):
        if nid not in seen:
            seen.add(nid)
            nodes.append({"id": nid, "kind": kind, "label": str(label)[:120], **extra})

    core = "project"
    node(core, "project", (conv.get("title") or conversation_id).replace("ИИ-директор — ", ""))
    tasks = sorted((r for r in records(service) if r.get("conversation_id") == conversation_id),
                   key=lambda r: str(r.get("updated_at")))
    for t in tasks:
        tid = t["task_id"]
        node(tid, "task", t.get("title", tid), status=t.get("status"), cost_usd=t.get("cost_usd"), at=t.get("updated_at"))
        edges.append({"from": core, "to": tid, "kind": "contains"})
        for st in (t.get("steps") or {}).values():
            sid = tid + "." + st["id"]
            node(sid, "step", st.get("role") or st["id"], status=st.get("status"), cost_usd=st.get("cost_usd"),
                 factory_role=st.get("factory_role"), parent=tid)
            edges.append({"from": tid, "to": sid, "kind": "contains"})
            for dep in st.get("depends_on") or []:
                edges.append({"from": tid + "." + dep, "to": sid, "kind": "depends_on"})
            if st.get("model"):
                mid = "model:" + st["model"]
                node(mid, "model", st["model"])
                edges.append({"from": sid, "to": mid, "kind": "used"})
        for im in t.get("images") or []:
            iid = "file:" + tid + ":" + str(im.get("filename"))
            node(iid, "file", (im.get("filename") or "картинка") + " · " + str(im.get("model")), parent=tid,
                 cost_usd=im.get("cost_usd"))
            edges.append({"from": tid, "to": iid, "kind": "produced"})
        if t.get("status") == "COMPLETED":
            rid = "file:" + tid + ":result"
            node(rid, "file", "Итоговый ответ", parent=tid)
            edges.append({"from": tid, "to": rid, "kind": "produced"})
    try:
        view = service.project_memory_view(conversation_id)
        for f in view.get("facts", []):
            did = "fact:" + f["id"]
            node(did, "decision", f["fact"][:90], fact_kind=f["kind"])
            edges.append({"from": core, "to": did, "kind": "rule"})
    except Exception:
        pass
    return {"nodes": nodes, "edges": edges,
            "counts": {"nodes": len(nodes), "edges": len(edges), "tasks": len(tasks)}}
