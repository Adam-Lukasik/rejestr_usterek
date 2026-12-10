# -*- coding: utf-8 -*-
"""tickets_service.py — System Zgłoszeń: logika biznesowa ticketów (ECR/ECN/zadania).

System działa wyłącznie na serwerze centralnym (RU_SERVER=1). Tabele ticketów
nie wchodzą do synchronizacji przyrostowej (sync_service.SPECS) — żyją tylko
na serwerze.

Model uprawnień — trzy niezależne wymiary:
1. rola (users.role): admin/technik/podglad/operator — dostęp do Rejestru Usterek
2. flaga is_ticket_admin — administracja Systemem Zgłoszeń (kasowanie ticketów,
   działy, pola zgłoszeniowe użytkowników, konta operatorów)
3. flaga is_manager + department — kierownictwo operacyjne działu

SQL pisany pod dual-backend SQLite/PostgreSQL (zasady z AGENTS.md):
bez rowid/sqlite_master/parametrów nazwanych, ORDER BY z tie-breakerem,
INSERT OR REPLACE przechodzi przez db_layer.
"""

import json
import uuid as _uuid
from datetime import datetime as _dt

import db_layer

# ── Stałe workflow ──────────────────────────────────────────────────────────

STATUSES = ("new", "in_progress", "verification", "closed", "rejected", "on_hold")
OPEN_STATUSES = ("new", "in_progress", "verification", "on_hold")
PRIORITIES = ("low", "normal", "high", "critical")

# Dozwolone przejścia statusów (graf workflow)
TRANSITIONS = {
    "new":          ("in_progress", "on_hold", "rejected"),
    "in_progress":  ("verification", "on_hold", "rejected", "new"),
    "verification": ("closed", "in_progress"),
    "on_hold":      ("new", "in_progress", "rejected"),
    "closed":       ("in_progress",),   # reopen
    "rejected":     ("new",),           # reopen
}

# Przejścia, które wykonawca (assignee) może zrobić sam na własnym tickecie
ASSIGNEE_TRANSITIONS = {
    ("new", "in_progress"),
    ("in_progress", "verification"),
}

DEFAULT_TICKET_TYPES = [
    {"key": "ecr",         "prefix": "ECR", "pl": "ECR — wniosek o zmianę",    "en": "ECR — change request",      "de": "ECR — Änderungsantrag"},
    {"key": "ecn",         "prefix": "ECN", "pl": "ECN — wdrożenie zmiany",    "en": "ECN — change notice",       "de": "ECN — Änderungsmitteilung"},
    {"key": "zadanie",     "prefix": "ZAD", "pl": "Zadanie",                   "en": "Task",                      "de": "Aufgabe"},
    {"key": "usterka_prod", "prefix": "UP", "pl": "Usterka produkcyjna",       "en": "Production defect",         "de": "Produktionsmangel"},
]


# ── Połączenie z bazą (jak zuken_service) ───────────────────────────────────

_DB_PATH = None

def configure(db_path):
    """db_path: sciezka albo callable zwracajacy sciezke (lazy — testy nadpisuja app.DB_PATH)."""
    global _DB_PATH
    _DB_PATH = db_path

def get_db():
    path = _DB_PATH() if callable(_DB_PATH) else _DB_PATH
    if path:
        return db_layer.connect(path, wal=True)
    return db_layer.connect(wal=True)


def _now():
    return _dt.now().isoformat(timespec="seconds")


def _today():
    return _dt.now().date().isoformat()


# ── Inicjalizacja tabel ─────────────────────────────────────────────────────

def init_tickets_tables(conn=None):
    """Tworzy tabele Systemu Zgłoszeń + migruje kolumny users (idempotentne)."""
    close = False
    if conn is None:
        conn = get_db()
        close = True
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS tickets (
            id TEXT PRIMARY KEY,
            number TEXT UNIQUE NOT NULL,
            type TEXT NOT NULL,
            title TEXT NOT NULL,
            description TEXT DEFAULT '',
            department TEXT NOT NULL,
            priority TEXT NOT NULL DEFAULT 'normal',
            status TEXT NOT NULL DEFAULT 'new',
            project_ps TEXT DEFAULT '',
            record_id TEXT DEFAULT '',
            assignee_id TEXT DEFAULT '',
            due_date TEXT DEFAULT '',
            created_by TEXT NOT NULL,
            created TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            closed_by TEXT DEFAULT '',
            closed_at TEXT DEFAULT ''
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS departments (
            id TEXT PRIMARY KEY,
            key TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            color TEXT DEFAULT '#2563eb',
            webhook_url TEXT DEFAULT '',
            notify_new INTEGER DEFAULT 0,
            is_active INTEGER DEFAULT 1,
            created TEXT NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ticket_watchers (
            ticket_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            created TEXT NOT NULL,
            PRIMARY KEY (ticket_id, user_id)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ticket_comments (
            id TEXT PRIMARY KEY,
            ticket_id TEXT NOT NULL,
            author_id TEXT NOT NULL,
            body TEXT NOT NULL,
            created TEXT NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ticket_events (
            id TEXT PRIMARY KEY,
            ticket_id TEXT NOT NULL,
            ts TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            data TEXT DEFAULT ''
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ticket_photos (
            id TEXT PRIMARY KEY,
            ticket_id TEXT NOT NULL,
            filename TEXT NOT NULL,
            data BLOB NOT NULL,
            created TEXT NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ticket_documents (
            id TEXT PRIMARY KEY,
            ticket_id TEXT NOT NULL,
            filename TEXT NOT NULL,
            filesize INTEGER NOT NULL DEFAULT 0,
            data BLOB NOT NULL,
            created TEXT NOT NULL
        )
    """)

    # Indeksy pod kanban/kalendarz/listę
    for ddl in (
        "CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets(status)",
        "CREATE INDEX IF NOT EXISTS idx_tickets_dept ON tickets(department)",
        "CREATE INDEX IF NOT EXISTS idx_tickets_assignee ON tickets(assignee_id)",
        "CREATE INDEX IF NOT EXISTS idx_tickets_due ON tickets(due_date)",
        "CREATE INDEX IF NOT EXISTS idx_tickets_record ON tickets(record_id)",
        "CREATE INDEX IF NOT EXISTS idx_tevents_ticket ON ticket_events(ticket_id)",
        "CREATE INDEX IF NOT EXISTS idx_tcomments_ticket ON ticket_comments(ticket_id)",
    ):
        try:
            cur.execute(ddl)
        except Exception:
            pass

    # Migracja kolumn users (pola zgłoszeniowe)
    try:
        u_cols = {r["name"] for r in cur.execute("PRAGMA table_info(users)").fetchall()}
    except Exception:
        # PG: db_layer emuluje PRAGMA table_info, ale zachowajmy fallback
        u_cols = set()
    if u_cols:
        if "department" not in u_cols:
            cur.execute("ALTER TABLE users ADD COLUMN department TEXT DEFAULT ''")
        if "is_manager" not in u_cols:
            cur.execute("ALTER TABLE users ADD COLUMN is_manager INTEGER NOT NULL DEFAULT 0")
        if "teams_webhook" not in u_cols:
            cur.execute("ALTER TABLE users ADD COLUMN teams_webhook TEXT DEFAULT ''")
        if "is_ticket_admin" not in u_cols:
            cur.execute("ALTER TABLE users ADD COLUMN is_ticket_admin INTEGER NOT NULL DEFAULT 0")

    conn.commit()
    if close:
        conn.close()


# ── Słowniki: typy ticketów i działy ────────────────────────────────────────

def get_ticket_types(conn=None):
    """Typy ticketów ze słownika lists.ticket_types; fallback — domyślne."""
    close = False
    if conn is None:
        conn = get_db()
        close = True
    try:
        row = conn.execute(
            "SELECT value FROM lists WHERE key = 'lists'").fetchone()
        if row:
            data = json.loads(row[0]) if isinstance(row[0], str) else {}
            types = data.get("ticket_types")
            if isinstance(types, list) and types:
                return [t for t in types if isinstance(t, dict) and t.get("key")]
    except Exception:
        pass
    finally:
        if close:
            conn.close()
    return list(DEFAULT_TICKET_TYPES)


def get_type_keys(conn=None):
    return {t["key"] for t in get_ticket_types(conn)}


def list_departments(active_only=False, conn=None):
    close = False
    if conn is None:
        conn = get_db()
        close = True
    q = "SELECT id, key, name, color, webhook_url, notify_new, is_active, created FROM departments"
    if active_only:
        q += " WHERE is_active = 1"
    q += " ORDER BY name ASC, key ASC"
    rows = [dict(r) for r in conn.execute(q).fetchall()]
    if close:
        conn.close()
    return rows


def get_department(key, conn=None):
    close = False
    if conn is None:
        conn = get_db()
        close = True
    row = conn.execute(
        "SELECT id, key, name, color, webhook_url, notify_new, is_active, created"
        " FROM departments WHERE key = ?", (key,)).fetchone()
    if close:
        conn.close()
    return dict(row) if row else None


def dept_public(d):
    """Dział bez webhook_url — do publicznych odpowiedzi API."""
    return {k: d[k] for k in ("id", "key", "name", "color", "notify_new", "is_active")}


def create_department(key, name, color="#2563eb", webhook_url="", notify_new=0):
    conn = get_db()
    did = str(_uuid.uuid4())
    conn.execute(
        "INSERT INTO departments (id, key, name, color, webhook_url, notify_new, is_active, created)"
        " VALUES (?,?,?,?,?,?,1,?)",
        (did, key, name, color or "#2563eb", webhook_url or "", 1 if notify_new else 0, _now()))
    conn.commit()
    conn.close()
    return did


def update_department(dept_id, **fields):
    allowed = {"key", "name", "color", "webhook_url", "notify_new", "is_active"}
    sets, params = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k} = ?")
            params.append(1 if k in ("notify_new", "is_active") and v else
                          0 if k in ("notify_new", "is_active") else v)
    if not sets:
        return False
    params.append(dept_id)
    conn = get_db()
    conn.execute(f"UPDATE departments SET {', '.join(sets)} WHERE id = ?", tuple(params))
    conn.commit()
    conn.close()
    return True


def delete_department(dept_id):
    """Kasuje dział — tylko gdy nie ma ticketów ani użytkowników w dziale."""
    conn = get_db()
    row = conn.execute("SELECT key FROM departments WHERE id = ?", (dept_id,)).fetchone()
    if not row:
        conn.close()
        return "not_found"
    key = row[0]
    n_tickets = conn.execute(
        "SELECT COUNT(*) FROM tickets WHERE department = ?", (key,)).fetchone()[0]
    n_users = conn.execute(
        "SELECT COUNT(*) FROM users WHERE department = ?", (key,)).fetchone()[0]
    if n_tickets or n_users:
        conn.close()
        return "in_use"
    conn.execute("DELETE FROM departments WHERE id = ?", (dept_id,))
    conn.commit()
    conn.close()
    return "ok"


# ── Uprawnienia ─────────────────────────────────────────────────────────────

def is_ticket_admin(user):
    return bool(user and user.get("is_ticket_admin"))


def is_manager_of(user, dept_key):
    """Kierownik działu (albo ticket admin — zarządza wszystkimi działami)."""
    if not user:
        return False
    if is_ticket_admin(user):
        return True
    return bool(user.get("is_manager")) and (user.get("department") or "") == dept_key


def can_edit_ticket(user, ticket):
    return is_manager_of(user, ticket.get("department", ""))


def can_delete_ticket(user):
    return is_ticket_admin(user)


def can_move(user, ticket, target_status):
    """Czy user może przesunąć ticket do target_status (graf + uprawnienia)."""
    cur = ticket.get("status", "new")
    if target_status not in TRANSITIONS.get(cur, ()):
        return False
    if is_manager_of(user, ticket.get("department", "")):
        return True
    if (cur, target_status) in ASSIGNEE_TRANSITIONS:
        return ticket.get("assignee_id") and ticket["assignee_id"] == user.get("id")
    return False


def valid_transition(cur, target):
    return target in TRANSITIONS.get(cur, ())


# ── Numeracja ───────────────────────────────────────────────────────────────

def next_ticket_number(conn, type_key, prefix=""):
    """Sekwencja per typ+rok w app_state — inkrementacja w transakcji wywołującego."""
    year = _dt.now().year
    key = f"ticket_seq:{type_key}:{year}"
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    seq = int(row[0]) + 1 if row and str(row[0]).isdigit() else 1
    conn.execute(
        "INSERT INTO app_state (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(seq)))
    if not prefix:
        prefix = "".join(ch for ch in type_key.upper() if ch.isalnum()) or "ZG"
    return f"{prefix}-{year}-{seq:04d}"


# ── Eventy (historia automatyczna) ─────────────────────────────────────────

def add_event(conn, ticket_id, actor_id, kind, data=None):
    conn.execute(
        "INSERT INTO ticket_events (id, ticket_id, ts, actor_id, kind, data)"
        " VALUES (?,?,?,?,?,?)",
        (str(_uuid.uuid4()), ticket_id, _now(), actor_id or "",
         kind, json.dumps(data or {}, ensure_ascii=False)))


# ── CRUD ticketów ───────────────────────────────────────────────────────────

def create_ticket(user, title, type_key, department, description="",
                  project_ps="", record_id=""):
    """Tworzy ticket. Zwraca dict ticketa. Walidacja pól wymaganych."""
    conn = get_db()
    type_entry = next((t for t in get_ticket_types(conn) if t["key"] == type_key), None)
    if not type_entry:
        conn.close()
        raise ValueError("badTicketType")
    dept = get_department(department, conn)
    if not dept or not dept["is_active"]:
        conn.close()
        raise ValueError("deptRequired")

    tid = str(_uuid.uuid4())
    now = _now()
    number = next_ticket_number(conn, type_key, prefix=type_entry.get("prefix") or "")
    conn.execute("""
        INSERT INTO tickets (id, number, type, title, description, department,
            priority, status, project_ps, record_id, assignee_id, due_date,
            created_by, created, updated_at, closed_by, closed_at)
        VALUES (?,?,?,?,?,?, 'normal', 'new', ?,?, '', '', ?,?,?, '', '')
    """, (tid, number, type_key, title, description or "", department,
          project_ps or "", record_id or "", user["id"], now, now))
    add_event(conn, tid, user["id"], "created", {"number": number, "type": type_key})
    conn.commit()
    tk = get_ticket(tid, conn=conn)
    conn.close()
    return tk


def get_ticket(ticket_id, conn=None):
    close = False
    if conn is None:
        conn = get_db()
        close = True
    row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    if close:
        conn.close()
    return dict(row) if row else None


def update_ticket(user, ticket_id, fields, expected_updated_at=None):
    """Edycja pól ticketa (manager działu / ticket admin).
    expected_updated_at — optymistyczna blokada: gdy podana i nie zgadza się
    z bazą, zwraca ('conflict', aktualny_wiersz)."""
    ticket = get_ticket(ticket_id)
    if not ticket:
        return None
    allowed = {"title", "description", "type", "department", "project_ps", "record_id"}
    sets, params, changes = [], [], {}
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k} = ?")
            params.append(v)
            if str(ticket.get(k) or "") != str(v or ""):
                changes[k] = {"from": ticket.get(k) or "", "to": v or ""}
    if not sets:
        return ticket
    sets.append("updated_at = ?")
    params.append(_now())
    params.append(ticket_id)
    conn = get_db()
    if expected_updated_at:
        row = conn.execute("SELECT updated_at FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if row and row[0] != expected_updated_at:
            cur = dict(row)
            conn.close()
            return ("conflict", cur)
    conn.execute(f"UPDATE tickets SET {', '.join(sets)} WHERE id = ?", tuple(params))
    if changes:
        add_event(conn, ticket_id, user["id"], "edited", changes)
    conn.commit()
    tk = get_ticket(ticket_id, conn=conn)
    conn.close()
    return tk


def delete_ticket(ticket_id):
    """Kasuje ticket z dziećmi (jawne kasowanie — FK wyłączone)."""
    conn = get_db()
    conn.execute("DELETE FROM ticket_photos WHERE ticket_id = ?", (ticket_id,))
    conn.execute("DELETE FROM ticket_documents WHERE ticket_id = ?", (ticket_id,))
    conn.execute("DELETE FROM ticket_comments WHERE ticket_id = ?", (ticket_id,))
    conn.execute("DELETE FROM ticket_events WHERE ticket_id = ?", (ticket_id,))
    conn.execute("DELETE FROM ticket_watchers WHERE ticket_id = ?", (ticket_id,))
    conn.execute("DELETE FROM tickets WHERE id = ?", (ticket_id,))
    conn.commit()
    conn.close()


def set_status(user, ticket_id, target, reason=""):
    """Zmiana statusu z walidacją grafu i uprawnień.
    Zwraca (ticket, error_key). Cofnięcie z weryfikacji wymaga reason."""
    conn = get_db()
    row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    if not row:
        conn.close()
        return None, "notFound"
    ticket = dict(row)
    cur = ticket["status"]
    if not valid_transition(cur, target):
        conn.close()
        return None, "badStatusTransition"
    if not can_move(user, ticket, target):
        conn.close()
        return None, "ticketForbidden"
    if cur == "verification" and target == "in_progress" and not (reason or "").strip():
        conn.close()
        return None, "reasonRequired"

    now = _now()
    extra, params = "", []
    if target == "closed":
        extra = ", closed_by = ?, closed_at = ?"
        params = [user["id"], now]
    conn.execute(
        f"UPDATE tickets SET status = ?, updated_at = ?{extra} WHERE id = ?",
        tuple([target, now] + params + [ticket_id]))
    add_event(conn, ticket_id, user["id"], "status",
              {"from": cur, "to": target, "reason": reason or ""})
    if reason.strip():
        conn.execute(
            "INSERT INTO ticket_comments (id, ticket_id, author_id, body, created)"
            " VALUES (?,?,?,?,?)",
            (str(_uuid.uuid4()), ticket_id, user["id"],
             f"[{cur} → {target}] {reason.strip()}", now))
    conn.commit()
    tk = get_ticket(ticket_id, conn=conn)
    conn.close()
    return tk, None


def assign_ticket(user, ticket_id, assignee_id=None, due_date=None, priority=None):
    """Przydział/termin/priorytet (manager działu / ticket admin).
    Manager może przydzielać tylko osobom ze swojego działu; ticket admin — dowolnie."""
    conn = get_db()
    row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    if not row:
        conn.close()
        return None, "notFound"
    ticket = dict(row)
    if not can_edit_ticket(user, ticket):
        conn.close()
        return None, "ticketForbidden"

    changes = {}
    sets, params = [], []
    if assignee_id is not None:
        if assignee_id:
            u = conn.execute(
                "SELECT id, department, is_active FROM users WHERE id = ?",
                (assignee_id,)).fetchone()
            if not u or not u["is_active"]:
                conn.close()
                return None, "userNotFound"
            if not is_ticket_admin(user) and (u["department"] or "") != ticket["department"]:
                conn.close()
                return None, "assigneeNotInDept"
        if assignee_id != (ticket["assignee_id"] or ""):
            changes["assignee"] = {"from": ticket["assignee_id"] or "", "to": assignee_id}
        sets.append("assignee_id = ?")
        params.append(assignee_id)
    if due_date is not None:
        dd = (due_date or "").strip()
        if dd:
            try:
                _dt.strptime(dd, "%Y-%m-%d")
            except ValueError:
                conn.close()
                return None, "badDueDate"
        if dd != (ticket["due_date"] or ""):
            changes["due_date"] = {"from": ticket["due_date"] or "", "to": dd}
        sets.append("due_date = ?")
        params.append(dd)
    if priority is not None:
        if priority not in PRIORITIES:
            conn.close()
            return None, "badPriority"
        if priority != ticket["priority"]:
            changes["priority"] = {"from": ticket["priority"], "to": priority}
        sets.append("priority = ?")
        params.append(priority)

    if not sets:
        conn.close()
        return ticket, None
    sets.append("updated_at = ?")
    params.append(_now())
    params.append(ticket_id)
    conn.execute(f"UPDATE tickets SET {', '.join(sets)} WHERE id = ?", tuple(params))
    for kind, ch in changes.items():
        add_event(conn, ticket_id, user["id"], kind, ch)
    conn.commit()
    tk = get_ticket(ticket_id, conn=conn)
    conn.close()
    return tk, None


# ── Komentarze / obserwatorzy / eventy ──────────────────────────────────────

def add_comment(user, ticket_id, body):
    conn = get_db()
    cid = str(_uuid.uuid4())
    conn.execute(
        "INSERT INTO ticket_comments (id, ticket_id, author_id, body, created)"
        " VALUES (?,?,?,?,?)",
        (cid, ticket_id, user["id"], body, _now()))
    conn.execute("UPDATE tickets SET updated_at = ? WHERE id = ?", (_now(), ticket_id))
    conn.commit()
    conn.close()
    return cid


def delete_comment(user, comment_id):
    """Autor w ciągu 15 min albo ticket admin."""
    conn = get_db()
    row = conn.execute(
        "SELECT id, author_id, created FROM ticket_comments WHERE id = ?",
        (comment_id,)).fetchone()
    if not row:
        conn.close()
        return "not_found"
    ok = is_ticket_admin(user)
    if not ok and row["author_id"] == user.get("id"):
        try:
            age = (_dt.now() - _dt.fromisoformat(row["created"])).total_seconds()
            ok = age <= 15 * 60
        except Exception:
            ok = False
    if not ok:
        conn.close()
        return "forbidden"
    conn.execute("DELETE FROM ticket_comments WHERE id = ?", (comment_id,))
    conn.commit()
    conn.close()
    return "ok"


def toggle_watcher(user, ticket_id):
    """Przełącza obserwację; zwraca True gdy po operacji user obserwuje."""
    conn = get_db()
    row = conn.execute(
        "SELECT 1 AS x FROM ticket_watchers WHERE ticket_id = ? AND user_id = ?",
        (ticket_id, user["id"])).fetchone()
    if row:
        conn.execute(
            "DELETE FROM ticket_watchers WHERE ticket_id = ? AND user_id = ?",
            (ticket_id, user["id"]))
        watching = False
    else:
        conn.execute(
            "INSERT INTO ticket_watchers (ticket_id, user_id, created) VALUES (?,?,?)",
            (ticket_id, user["id"], _now()))
        watching = True
    conn.commit()
    conn.close()
    return watching


def get_comments(ticket_id, conn=None):
    close = False
    if conn is None:
        conn = get_db()
        close = True
    rows = conn.execute("""
        SELECT c.id, c.ticket_id, c.author_id, c.body, c.created,
               u.full_name AS author_name, u.username AS author_username
        FROM ticket_comments c
        LEFT JOIN users u ON u.id = c.author_id
        WHERE c.ticket_id = ?
        ORDER BY c.created ASC, c.id ASC
    """, (ticket_id,)).fetchall()
    if close:
        conn.close()
    return [dict(r) for r in rows]


def get_events(ticket_id, conn=None):
    close = False
    if conn is None:
        conn = get_db()
        close = True
    rows = conn.execute("""
        SELECT e.id, e.ticket_id, e.ts, e.actor_id, e.kind, e.data,
               u.full_name AS actor_name
        FROM ticket_events e
        LEFT JOIN users u ON u.id = e.actor_id
        WHERE e.ticket_id = ?
        ORDER BY e.ts ASC, e.id ASC
    """, (ticket_id,)).fetchall()
    if close:
        conn.close()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["data"] = json.loads(d.get("data") or "{}")
        except Exception:
            d["data"] = {}
        out.append(d)
    return out


def get_watchers(ticket_id, conn=None):
    close = False
    if conn is None:
        conn = get_db()
        close = True
    rows = conn.execute("""
        SELECT w.user_id, w.created, u.full_name, u.username
        FROM ticket_watchers w
        LEFT JOIN users u ON u.id = w.user_id
        WHERE w.ticket_id = ?
        ORDER BY w.created ASC, w.user_id ASC
    """, (ticket_id,)).fetchall()
    if close:
        conn.close()
    return [dict(r) for r in rows]


# ── Lista / filtry ──────────────────────────────────────────────────────────

def list_tickets(status=None, department=None, type_key=None, priority=None,
                 assignee_id=None, watcher_id=None, created_by=None,
                 project_ps=None, record_id=None, q=None,
                 due_from=None, due_to=None, overdue=False, summary=False):
    """Lista ticketów z filtrami. summary=True — bez description (lekkie, do kanbana)."""
    conn = get_db()
    cols = ("id, number, type, title, department, priority, status, project_ps,"
            " record_id, assignee_id, due_date, created_by, created, updated_at,"
            " closed_by, closed_at")
    if not summary:
        cols += ", description"
    where, params = [], []
    if status:
        if isinstance(status, (list, tuple)):
            where.append(f"status IN ({','.join('?' * len(status))})")
            params.extend(status)
        else:
            where.append("status = ?")
            params.append(status)
    if department:
        where.append("department = ?")
        params.append(department)
    if type_key:
        where.append("type = ?")
        params.append(type_key)
    if priority:
        where.append("priority = ?")
        params.append(priority)
    if assignee_id:
        where.append("assignee_id = ?")
        params.append(assignee_id)
    if watcher_id:
        where.append("id IN (SELECT ticket_id FROM ticket_watchers WHERE user_id = ?)")
        params.append(watcher_id)
    if created_by:
        where.append("created_by = ?")
        params.append(created_by)
    if project_ps:
        where.append("project_ps = ?")
        params.append(project_ps)
    if record_id:
        where.append("record_id = ?")
        params.append(record_id)
    if q:
        where.append("(title LIKE ? OR number LIKE ? OR description LIKE ?)")
        like = f"%{q}%"
        params.extend([like, like, like])
    if due_from:
        where.append("due_date >= ?")
        params.append(due_from)
    if due_to:
        where.append("due_date <= ? AND due_date != ''")
        params.append(due_to)
    if overdue:
        where.append("due_date != '' AND due_date < ?")
        params.append(_today())
        where.append("status NOT IN ('closed','rejected')")
    sql = f"SELECT {cols} FROM tickets"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created DESC, number DESC"
    rows = [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]

    # Liczby komentarzy/załączników + nazwy wykonawców jednym przebiegiem
    ids = [r["id"] for r in rows]
    if ids:
        ph = ",".join("?" * len(ids))
        counts = {}
        for r in conn.execute(
                f"SELECT ticket_id, COUNT(*) AS n FROM ticket_comments"
                f" WHERE ticket_id IN ({ph}) GROUP BY ticket_id", tuple(ids)).fetchall():
            counts.setdefault(r[0], {})["comments"] = r[1]
        for r in conn.execute(
                f"SELECT ticket_id, COUNT(*) AS n FROM ticket_photos"
                f" WHERE ticket_id IN ({ph}) GROUP BY ticket_id", tuple(ids)).fetchall():
            counts.setdefault(r[0], {})["photos"] = r[1]
        uids = sorted({r["assignee_id"] for r in rows if r["assignee_id"]} |
                      {r["created_by"] for r in rows if r["created_by"]})
        names = {}
        if uids:
            uph = ",".join("?" * len(uids))
            for r in conn.execute(
                    f"SELECT id, full_name, username FROM users WHERE id IN ({uph})",
                    tuple(uids)).fetchall():
                names[r[0]] = r["full_name"] or r["username"]
        for r in rows:
            c = counts.get(r["id"], {})
            r["comments_count"] = c.get("comments", 0)
            r["photos_count"] = c.get("photos", 0)
            r["assignee_name"] = names.get(r["assignee_id"], "")
            r["creator_name"] = names.get(r["created_by"], "")
    conn.close()
    return rows


def ticket_detail(ticket_id, user):
    """Pełny detal: ticket + komentarze + eventy + obserwatorzy + flagi uprawnień."""
    conn = get_db()
    tk = get_ticket(ticket_id, conn=conn)
    if not tk:
        conn.close()
        return None
    tk["comments"] = get_comments(ticket_id, conn=conn)
    tk["events"] = get_events(ticket_id, conn=conn)
    tk["watchers"] = get_watchers(ticket_id, conn=conn)
    tk["watching"] = any(w["user_id"] == user["id"] for w in tk["watchers"])
    tk["photos"] = [dict(r) for r in conn.execute(
        "SELECT id, filename, created FROM ticket_photos WHERE ticket_id = ?"
        " ORDER BY created ASC, id ASC", (ticket_id,)).fetchall()]
    tk["documents"] = [dict(r) for r in conn.execute(
        "SELECT id, filename, filesize, created FROM ticket_documents"
        " WHERE ticket_id = ? ORDER BY created ASC, id ASC", (ticket_id,)).fetchall()]
    # nazwy wykonawcy/zgłaszającego/zamykającego
    uids = sorted({x for x in (tk["assignee_id"], tk["created_by"], tk["closed_by"]) if x})
    names = {}
    if uids:
        uph = ",".join("?" * len(uids))
        for r in conn.execute(
                f"SELECT id, full_name, username, department FROM users WHERE id IN ({uph})",
                tuple(uids)).fetchall():
            names[r[0]] = {"name": r["full_name"] or r["username"], "department": r["department"] or ""}
    tk["assignee_name"] = names.get(tk["assignee_id"], {}).get("name", "")
    tk["creator_name"] = names.get(tk["created_by"], {}).get("name", "")
    tk["closed_by_name"] = names.get(tk["closed_by"], {}).get("name", "")
    # flagi uprawnień dla UI
    mgr = is_manager_of(user, tk["department"])
    allowed_targets = [t for t in TRANSITIONS.get(tk["status"], ())
                       if can_move(user, tk, t)]
    tk["can"] = {
        "edit": mgr,
        "assign": mgr,
        "delete": can_delete_ticket(user),
        "move_to": allowed_targets,
    }
    conn.close()
    return tk


# ── Liczniki do badge'y ─────────────────────────────────────────────────────

def badge_counts(user):
    """moje otwarte (wykonawca) + nowe w moim dziale (dla kierownika)."""
    conn = get_db()
    mine = conn.execute(
        "SELECT COUNT(*) FROM tickets WHERE assignee_id = ? AND status IN ('new','in_progress','verification','on_hold')",
        (user["id"],)).fetchone()[0]
    dept_new = 0
    if user.get("is_manager") and user.get("department"):
        dept_new = conn.execute(
            "SELECT COUNT(*) FROM tickets WHERE department = ? AND status = 'new'",
            (user["department"],)).fetchone()[0]
    overdue = conn.execute(
        "SELECT COUNT(*) FROM tickets WHERE assignee_id = ? AND due_date != ''"
        " AND due_date < ? AND status NOT IN ('closed','rejected')",
        (user["id"], _today())).fetchone()[0]
    conn.close()
    return {"mine_open": mine, "dept_new": dept_new, "mine_overdue": overdue}


# ── Lista projektów PS (lekka, dla operatorów) ──────────────────────────────

def list_project_codes():
    """Kody PS z rejestru/projektów — do selecta w formularzu ticketu."""
    conn = get_db()
    codes = set()
    try:
        for r in conn.execute(
                "SELECT DISTINCT projekt FROM records WHERE projekt IS NOT NULL AND projekt != ''"
                " ORDER BY projekt ASC").fetchall():
            codes.add(r[0])
    except Exception:
        pass
    try:
        for r in conn.execute(
                "SELECT DISTINCT ps_code FROM zuken_projects WHERE ps_code IS NOT NULL AND ps_code != ''").fetchall():
            codes.add(r[0])
    except Exception:
        pass
    conn.close()
    return sorted(codes)
