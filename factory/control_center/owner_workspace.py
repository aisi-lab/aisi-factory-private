"""Durable workspace for the owner of this installation and their members.

Every project and conversation belongs to an account (owner_login; NULL = the
owner, as all data from before accounts).  The owner sees everything; a member
sees and selects only their own projects and conversations (member_workspace).
"""

from __future__ import annotations

import unicodedata

from ..ids import new_id, utc_now


class WorkspaceInputError(ValueError):
    """Invalid profile or selection; safe to return as HTTP 400."""


class NotVisible(LookupError):
    """Another account's project/conversation/file: for a member it does not exist (HTTP 404)."""


def initialize(db):
    # Serialize additive migration, including concurrent first startup.
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS installation_owner (
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
            owner_id TEXT NOT NULL UNIQUE,
            login TEXT NOT NULL,
            display_name TEXT NOT NULL,
            selected_project_id TEXT,
            selected_conversation_id TEXT NOT NULL DEFAULT 'director'
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS owner_workspace_projects (
            path TEXT PRIMARY KEY,
            project_id TEXT NOT NULL UNIQUE,
            director_conversation_id TEXT UNIQUE
        )""")
        columns = {r[1] for r in conn.execute("PRAGMA table_info(chat_conversations)")}
        if "project_id" not in columns:
            # NULL preserves all old conversations as global, without reassigning messages.
            conn.execute("ALTER TABLE chat_conversations ADD COLUMN project_id TEXT")
        # owner_login NULL = the owner's (everything created before accounts).
        if "owner_login" not in columns:
            conn.execute("ALTER TABLE chat_conversations ADD COLUMN owner_login TEXT")
        if "owner_login" not in {r[1] for r in conn.execute("PRAGMA table_info(owner_workspace_projects)")}:
            conn.execute("ALTER TABLE owner_workspace_projects ADD COLUMN owner_login TEXT")
        if "archived_at" not in {r[1] for r in conn.execute("PRAGMA table_info(owner_workspace_projects)")}:
            conn.execute("ALTER TABLE owner_workspace_projects ADD COLUMN archived_at TEXT")
        if "budget_usd" not in {r[1] for r in conn.execute("PRAGMA table_info(owner_workspace_projects)")}:
            # Owner-set money limit of the project; NULL = only the factory-wide cap.
            conn.execute("ALTER TABLE owner_workspace_projects ADD COLUMN budget_usd REAL")
        conn.execute("""CREATE TABLE IF NOT EXISTS member_workspace (
            login TEXT PRIMARY KEY,
            selected_project_id TEXT,
            selected_conversation_id TEXT
        )""")
        conn.execute("""INSERT OR IGNORE INTO installation_owner
            (singleton, owner_id, login, display_name) VALUES (1, ?, 'owner', 'Владелец')""",
                     (new_id("owner"),))


def owner_profile(db):
    with db.connect() as conn:
        return dict(conn.execute(
            "SELECT owner_id, login, display_name FROM installation_owner WHERE singleton=1"
        ).fetchone())


def _profile_text(value, field, maximum):
    if not isinstance(value, str):
        raise WorkspaceInputError(f"{field} must be a string")
    value = value.strip()
    if (not 1 <= len(value) <= maximum
            or any(unicodedata.category(c).startswith("C") for c in value)
            or (field == "login" and any(c.isspace() for c in value))):
        raise WorkspaceInputError(f"invalid {field}")
    return value


def _projects(conn):
    # Both sources already store paths. Never resolve, stat or scan them here.
    by_path = {}
    for row in conn.execute("SELECT * FROM control_projects ORDER BY created_at, project_id"):
        by_path.setdefault(row["path"], {
            "project_id": row["project_id"], "path": row["path"],
            "name": row["name"], "kind": "REAL",
        })
    for row in conn.execute("SELECT * FROM project_catalog ORDER BY path"):
        previous = by_path.get(row["path"], {})
        by_path[row["path"]] = {
            "project_id": previous.get("project_id"),
            **{k: row[k] for k in ("path", "name", "kind", "branch", "head_sha")},
        }
    projects = []
    for path, project in by_path.items():
        saved = conn.execute(
            "SELECT project_id, archived_at, budget_usd FROM owner_workspace_projects WHERE path=?", (path,)
        ).fetchone()
        if saved is None:
            candidate = project["project_id"] or new_id("proj")
            if conn.execute("SELECT 1 FROM owner_workspace_projects WHERE project_id=?",
                            (candidate,)).fetchone():
                candidate = new_id("proj")
            conn.execute("INSERT INTO owner_workspace_projects (path, project_id) VALUES (?, ?)",
                         (path, candidate))
            project["project_id"] = candidate
        else:
            project["project_id"] = saved["project_id"]
        project["archived_at"] = saved["archived_at"] if saved else None
        project["archived"] = project["archived_at"] is not None
        project["budget_usd"] = saved["budget_usd"] if saved else None
        projects.append(project)
    return sorted(projects, key=lambda p: (p["kind"], p["name"], p["project_id"]))


def _project_director(conn, project):
    row = conn.execute("SELECT director_conversation_id, owner_login FROM owner_workspace_projects WHERE project_id=?",
                       (project["project_id"],)).fetchone()
    if row["director_conversation_id"]:
        return row["director_conversation_id"]
    conversation_id = new_id("project-director")
    now = utc_now()
    # Use the existing director kind: ChatService routes this exactly as director.
    # The dialog belongs to whoever owns the project.
    conn.execute("""INSERT INTO chat_conversations
        (conversation_id, kind, title, created_at, updated_at, project_id, owner_login)
        VALUES (?, 'director', ?, ?, ?, ?, ?)""",
                 (conversation_id, "ИИ-директор — " + project["name"], now, now, project["project_id"],
                  row["owner_login"]))
    conn.execute("UPDATE owner_workspace_projects SET director_conversation_id=? WHERE project_id=?",
                 (conversation_id, project["project_id"]))
    return conversation_id


def workspace(db, *, profile=None, selection=None):
    if profile is not None:
        if not isinstance(profile, dict) or set(profile) != {"login", "display_name"}:
            raise WorkspaceInputError("profile requires only login and display_name")
        login = _profile_text(profile["login"], "login", 64)
        display_name = _profile_text(profile["display_name"], "display_name", 120)
    if selection is not None:
        if (not isinstance(selection, dict) or "project_id" not in selection
                or set(selection) - {"project_id", "conversation_id"}):
            raise WorkspaceInputError("selection requires project_id and optional conversation_id")
        project_id = selection["project_id"]
        if project_id is not None and (not isinstance(project_id, str) or not project_id):
            raise WorkspaceInputError("project_id must be null or a nonempty string")
        if "conversation_id" in selection and (
                not isinstance(selection["conversation_id"], str) or not selection["conversation_id"]):
            raise WorkspaceInputError("conversation_id must be a nonempty string")

    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        projects = _projects(conn)
        now = utc_now()
        conn.execute("""INSERT OR IGNORE INTO chat_conversations
            (conversation_id, kind, title, created_at, updated_at)
            VALUES ('director', 'director', 'ИИ-директор', ?, ?)""", (now, now))
        if profile is not None:
            conn.execute("UPDATE installation_owner SET login=?, display_name=? WHERE singleton=1",
                         (login, display_name))
        if selection is not None:
            project = next((p for p in projects if p["project_id"] == project_id), None)
            if project_id is not None and project is None:
                raise WorkspaceInputError("unknown project_id")
            conversation_id = selection.get("conversation_id")
            if conversation_id is None:
                conversation_id = _project_director(conn, project) if project else "director"
            conversation = conn.execute(
                "SELECT project_id FROM chat_conversations WHERE conversation_id=?", (conversation_id,)
            ).fetchone()
            if conversation is None or conversation["project_id"] != project_id:
                raise WorkspaceInputError("conversation does not belong to selected project")
            conn.execute("""UPDATE installation_owner
                SET selected_project_id=?, selected_conversation_id=? WHERE singleton=1""",
                         (project_id, conversation_id))
        owner = dict(conn.execute("SELECT * FROM installation_owner WHERE singleton=1").fetchone())
        # Explicit DTO columns: no credentials, session tokens or model selections.
        conversations = [dict(r) for r in conn.execute("""SELECT
            conversation_id, kind, agent_id, title, created_at, updated_at, project_id, owner_login
            FROM chat_conversations ORDER BY updated_at DESC, conversation_id""")]
        owners = {r["project_id"]: r["owner_login"] for r in conn.execute(
            "SELECT project_id, owner_login FROM owner_workspace_projects")}
        for project in projects:
            project["owner_login"] = owners.get(project["project_id"])
        return {
            "owner": {k: owner[k] for k in ("owner_id", "login", "display_name")},
            "projects": projects, "conversations": conversations,
            "selected_project_id": owner["selected_project_id"],
            "selected_conversation_id": owner["selected_conversation_id"],
        }


# --- members: each account sees only its own projects and conversations ---

def member_conversation_id(login):
    return "member-" + login


def conversation_owner(db, conversation_id):
    """(exists, owner_login) of a conversation; owner_login None = the owner's."""
    with db.connect() as conn:
        row = conn.execute("SELECT owner_login FROM chat_conversations WHERE conversation_id=?",
                           (conversation_id,)).fetchone()
    return (row is not None, row["owner_login"] if row else None)


def ensure_member_conversation(db, login):
    """The member's own director dialog (the owner's global 'director' is not theirs)."""
    conversation_id = member_conversation_id(login)
    now = utc_now()
    with db.connect() as conn:
        conn.execute("""INSERT OR IGNORE INTO chat_conversations
            (conversation_id, kind, title, created_at, updated_at, owner_login)
            VALUES (?, 'director', 'ИИ-директор', ?, ?, ?)""", (conversation_id, now, now, login))
    return conversation_id


def claim_project(db, project_id, login):
    """A project the member just created becomes theirs (before its dialog exists)."""
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _projects(conn)
        conn.execute("UPDATE owner_workspace_projects SET owner_login=? WHERE project_id=?", (login, project_id))


def member_workspace(db, login, display_name, *, selection=None):
    """The member's view: own projects and conversations only, own selection."""
    if selection is not None:
        if (not isinstance(selection, dict) or "project_id" not in selection
                or set(selection) - {"project_id", "conversation_id"}):
            raise WorkspaceInputError("selection requires project_id and optional conversation_id")
        project_id = selection["project_id"]
        if project_id is not None and (not isinstance(project_id, str) or not project_id):
            raise WorkspaceInputError("project_id must be null or a nonempty string")
        if "conversation_id" in selection and (
                not isinstance(selection["conversation_id"], str) or not selection["conversation_id"]):
            raise WorkspaceInputError("conversation_id must be a nonempty string")
    home = ensure_member_conversation(db, login)
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        mine = {r["project_id"] for r in conn.execute(
            "SELECT project_id FROM owner_workspace_projects WHERE owner_login=?", (login,))}
        projects = [{k: p[k] for k in ("project_id", "name", "kind", "archived", "archived_at")} | {"owner_login": login}
                    for p in _projects(conn) if p["project_id"] in mine]
        conn.execute("INSERT OR IGNORE INTO member_workspace (login, selected_conversation_id) VALUES (?, ?)",
                     (login, home))
        if selection is not None:
            project = next((p for p in projects if p["project_id"] == project_id), None)
            if project_id is not None and project is None:
                # Someone else's project does not exist for this member.
                raise NotVisible("project not found")
            conversation_id = selection.get("conversation_id")
            if conversation_id is None:
                conversation_id = _project_director(conn, project) if project else home
            conversation = conn.execute(
                "SELECT project_id, owner_login FROM chat_conversations WHERE conversation_id=?",
                (conversation_id,)).fetchone()
            if conversation is None or conversation["owner_login"] != login:
                raise NotVisible("conversation not found")
            if conversation["project_id"] != project_id:
                raise WorkspaceInputError("conversation does not belong to selected project")
            conn.execute("UPDATE member_workspace SET selected_project_id=?, selected_conversation_id=? WHERE login=?",
                         (project_id, conversation_id, login))
        state = conn.execute("SELECT * FROM member_workspace WHERE login=?", (login,)).fetchone()
        conversations = [dict(r) for r in conn.execute("""SELECT
            conversation_id, kind, agent_id, title, created_at, updated_at, project_id, owner_login
            FROM chat_conversations WHERE owner_login=? ORDER BY updated_at DESC, conversation_id""", (login,))]
        return {
            "owner": {"owner_id": None, "login": login, "display_name": display_name},
            "role": "member",
            "projects": projects, "conversations": conversations,
            "selected_project_id": state["selected_project_id"],
            "selected_conversation_id": state["selected_conversation_id"] or home,
        }


def _own_project(conn, project_id, member_login):
    if not isinstance(project_id, str) or not project_id:
        raise WorkspaceInputError("project_id required")
    _projects(conn)
    row = conn.execute("SELECT * FROM owner_workspace_projects WHERE project_id=?", (project_id,)).fetchone()
    if row is None or (member_login is not None and row["owner_login"] != member_login):
        raise NotVisible("project not found")
    return row


def new_project_conversation(db, payload, *, member_login=None):
    """One more director chat inside a project (same project memory and folder)."""
    if not isinstance(payload, dict) or set(payload) - {"project_id", "title"}:
        raise WorkspaceInputError("project_id and optional title")
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _own_project(conn, payload.get("project_id"), member_login)
        name = next((p["name"] for p in _projects(conn) if p["project_id"] == row["project_id"]), "Проект")
        count = conn.execute("SELECT COUNT(*) FROM chat_conversations WHERE project_id=?", (row["project_id"],)).fetchone()[0]
        title = _profile_text(payload.get("title") or ("Чат " + str(count + 1) + " — " + name), "title", 120)
        conversation_id = new_id("project-director")
        now = utc_now()
        conn.execute("""INSERT INTO chat_conversations
            (conversation_id, kind, title, created_at, updated_at, project_id, owner_login)
            VALUES (?, 'director', ?, ?, ?, ?, ?)""",
                     (conversation_id, title, now, now, row["project_id"], row["owner_login"]))
    return {"project_id": row["project_id"], "conversation_id": conversation_id, "title": title}


def rename_project(db, payload, *, member_login=None):
    if not isinstance(payload, dict) or set(payload) != {"project_id", "name"}:
        raise WorkspaceInputError("project_id and name required")
    name = _profile_text(payload["name"], "name", 80)
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _own_project(conn, payload["project_id"], member_login)
        old = next((p["name"] for p in _projects(conn) if p["project_id"] == row["project_id"]), None)
        conn.execute("UPDATE control_projects SET name=? WHERE path=?", (name, row["path"]))
        if conn.execute("SELECT 1 FROM project_catalog WHERE path=?", (row["path"],)).fetchone():
            conn.execute("UPDATE project_catalog SET name=? WHERE path=?", (name, row["path"]))
        if old:
            for cid, title in list(conn.execute("SELECT conversation_id, title FROM chat_conversations WHERE project_id=?", (row["project_id"],))):
                if title and old in title:
                    conn.execute("UPDATE chat_conversations SET title=? WHERE conversation_id=?", (title.replace(old, name), cid))
    return {"project_id": row["project_id"], "name": name}


def set_project_budget(db, payload):
    """Owner only: money limit of a project in USD, or null to remove it."""
    if not isinstance(payload, dict) or set(payload) != {"project_id", "budget_usd"}:
        raise WorkspaceInputError("project_id and budget_usd required")
    value = payload["budget_usd"]
    if value is not None:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not (0 <= value <= 10000):
            raise WorkspaceInputError("budget_usd must be 0..10000 or null")
        value = round(float(value), 2)
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _own_project(conn, payload["project_id"], None)
        conn.execute("UPDATE owner_workspace_projects SET budget_usd=? WHERE project_id=?", (value, row["project_id"]))
    return {"project_id": row["project_id"], "budget_usd": value}


def set_project_archived(db, payload, *, member_login=None):
    """Hide/restore a project without deleting its files, dialogs or task history."""
    if (not isinstance(payload, dict) or set(payload) != {"project_id", "archived"}
            or not isinstance(payload["project_id"], str) or not payload["project_id"]
            or type(payload["archived"]) is not bool):
        raise WorkspaceInputError("project_id and boolean archived required")
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _projects(conn)
        row = conn.execute("SELECT owner_login, archived_at FROM owner_workspace_projects WHERE project_id=?",
                           (payload["project_id"],)).fetchone()
        if row is None or (member_login is not None and row["owner_login"] != member_login):
            raise NotVisible("project not found")
        at = (row["archived_at"] or utc_now()) if payload["archived"] else None
        conn.execute("UPDATE owner_workspace_projects SET archived_at=? WHERE project_id=?",
                     (at, payload["project_id"]))
    return {"project_id": payload["project_id"], "archived": at is not None, "archived_at": at}
