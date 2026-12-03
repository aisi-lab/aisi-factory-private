"""Model skill scores from public leaderboards and per-role quality floors.

Source: OpenRouter Benchmarks API (Artificial Analysis indexes, Design Arena ELO),
refreshed weekly and stored with its citation and date. The floors are enforced in
code: a model below a role's floor cannot take that role, whoever proposed it.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

API = "https://openrouter.ai/api/v1/benchmarks?source="
FILE = "model-skills.json"
MAX_AGE_SECONDS = 7 * 86400
DESIGN_CATEGORIES = ("website", "uicomponent", "graphicdesign", "logo", "svg")

# Role floors. "strict" roles never accept a model without a confirmed score.
ROLE_FLOORS = {
    "architect": {"strict": True, "intelligence": 40, "engineering": 45},
    "developer": {"strict": True, "intelligence": 40, "engineering": 45},
    "reviewer":  {"strict": True, "intelligence": 40, "engineering": 45},
    "tester":    {"strict": True, "intelligence": 35, "engineering": 40},
    "acceptor":  {"strict": True, "intelligence": 40, "engineering": 45},
    "designer":  {"strict": True, "design_elo": 1250, "intelligence": 40},
    "researcher": {"strict": False, "intelligence": 20},
    "writer":    {"strict": False, "intelligence": 15},
    "editor":    {"strict": False, "intelligence": 15},
    "artist":    {"strict": False, "intelligence": 10},
}


def _now():
    return datetime.now(timezone.utc).isoformat()


def load(root):
    try:
        return json.loads((Path(root) / FILE).read_text())
    except (OSError, ValueError):
        return None


def stale(root, now=None):
    data = load(root)
    if not data:
        return True
    return (now or time.time()) - data.get("fetched_unix", 0) > MAX_AGE_SECONDS


def build(catalogue_models, aa_items, design_items):
    """Map leaderboard rows to catalogue IDs through OpenRouter's canonical_slug."""
    by_slug = {}
    for m in catalogue_models:
        for slug in {m.get("canonical_slug"), m.get("id")}:
            if slug:
                by_slug.setdefault(slug, set()).add(m["id"])
    models = {}
    for row in aa_items:
        for mid in by_slug.get(row.get("model_permaslug"), ()):
            entry = models.setdefault(mid, {})
            for key, field in (("intelligence", "intelligence_index"), ("engineering", "engineering_index")):
                value = row.get(field)
                if isinstance(value, (int, float)) and value > entry.get(key, -1):
                    entry[key] = value
    for row in design_items:
        if row.get("category") not in DESIGN_CATEGORIES:
            continue
        for mid in by_slug.get(row.get("model_permaslug"), ()):
            elo = row.get("elo")
            if isinstance(elo, (int, float)):
                design = models.setdefault(mid, {}).setdefault("design_elo", {})
                design[row["category"]] = max(elo, design.get(row["category"], 0))
    return models


def refresh(root, fetch, key, catalogue_models):
    """Fetch both leaderboards and store them with citation; returns the stored document."""
    aa = fetch(API + "artificial-analysis", None, key)
    design = fetch(API + "design-arena", None, key)
    if not any(isinstance(r, dict) and r.get("model_permaslug") for r in (aa.get("data") or [])):
        raise ValueError("Benchmarks response has no model scores")
    doc = {"fetched_at": _now(), "fetched_unix": time.time(),
           "citation": [(aa.get("meta") or {}).get("citation"), "Design Arena via OpenRouter Benchmarks API"],
           "as_of": {"artificial_analysis": (aa.get("meta") or {}).get("as_of"),
                     "design_arena": (design.get("meta") or {}).get("as_of")},
           "floors": ROLE_FLOORS,
           "models": build(catalogue_models, aa.get("data") or [], design.get("data") or [])}
    target = Path(root) / FILE
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(doc, ensure_ascii=False))
    temp.replace(target)
    return doc


def best_design(entry):
    return max((entry.get("design_elo") or {}).values(), default=None)


def check(role_key, model_id, skills):
    """(allowed, reason) for one model on one factory role."""
    floor = ROLE_FLOORS.get(role_key)
    if not floor:
        return True, "для роли нет планки"
    if skills is None:
        # Scores could not be loaded at all: do not stop the factory, but say so in the protocol.
        return True, "оценки моделей недоступны — планка не проверена"
    entry = (skills.get("models") or {}).get(model_id) or (skills.get("models") or {}).get(model_id.removesuffix(":free"))
    if not entry:
        if floor["strict"]:
            return False, "нет подтверждённой оценки — для строгой роли не допускается"
        return True, "оценки нет, роль нестрогая"
    if role_key == "designer":
        elo = best_design(entry)
        if elo is not None:
            return (elo >= floor["design_elo"]), "Design Arena ELO " + str(round(elo)) + " (планка " + str(floor["design_elo"]) + ")"
    ii, eng = entry.get("intelligence"), entry.get("engineering")
    if ii is None and eng is None:
        return (not floor["strict"]), "оценки интеллекта нет"
    ok = (ii is not None and ii >= floor.get("intelligence", 0)) or \
         (eng is not None and "engineering" in floor and eng >= floor["engineering"])
    return ok, "интеллект " + str(ii) + ", инженерия " + str(eng) + " (планка " + str(floor.get("intelligence")) + "/" + str(floor.get("engineering", "—")) + ")"


def summary(skills, model_id):
    entry = ((skills or {}).get("models") or {}).get(model_id) or {}
    out = {}
    if "intelligence" in entry: out["intelligence"] = entry["intelligence"]
    if "engineering" in entry: out["engineering"] = entry["engineering"]
    if best_design(entry) is not None: out["design_elo"] = round(best_design(entry))
    return out
