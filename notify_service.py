# -*- coding: utf-8 -*-
"""notify_service.py — powiadomienia Microsoft Teams dla Systemu Zgłoszeń.

Architektura:
- kolejka w pamięci + wątek roboczy (daemon) — API nigdy nie czeka na webhook
- płaski JSON pod Power Automate (routing po stronie flow: do osoby/kanału)
- retry z backoffem (3 próby), błędny webhook nie blokuje kolejki
- zdarzenia: assignment (do wykonawcy), new_in_dept (webhook działu, opcjonalne),
  overdue_digest (raz dziennie rano, per wykonawca z webhookiem)

Konfiguracja:
- teams_webhook w users (per osoba) i departments (per dział + flaga notify_new)
- public_url w app_state['tickets_public_url'] — baza deep linków #ticket=<id>
"""
import json
import threading
import time
import queue
import urllib.request
import urllib.error
from datetime import datetime as _dt

import db_layer

_DB_PATH = None
_PUBLIC_URL = {"value": ""}  # cache, odświeżany z app_state

_queue = queue.Queue()
_worker_started = False
_digest_started = False
_lock = threading.Lock()

# testowy rejestr payloadów (test_tickets.py podmienia transport)
_test_hook = None


def configure(db_path, public_url=""):
    global _DB_PATH
    _DB_PATH = db_path
    if public_url:
        _PUBLIC_URL["value"] = public_url.rstrip("/")


def _conn():
    # dual-engine (SQLite/PostgreSQL) — jak tickets_service; db_layer emuluje Row
    path = _DB_PATH() if callable(_DB_PATH) else _DB_PATH
    if path and db_layer.ENGINE == "sqlite":
        return db_layer.connect(path, wal=True)
    return db_layer.connect(wal=True)


def _get_public_url(conn=None):
    """Baza URL deep linków: app_state > configure() > pusty."""
    close = False
    if conn is None:
        conn = _conn()
        close = True
    try:
        row = conn.execute(
            "SELECT value FROM app_state WHERE key = 'tickets_public_url'").fetchone()
        if row and row[0]:
            return row[0].rstrip("/")
    except Exception:
        pass
    finally:
        if close:
            conn.close()
    return _PUBLIC_URL["value"]


def set_public_url(url):
    _PUBLIC_URL["value"] = (url or "").rstrip("/")


def ticket_link(ticket_id):
    base = _get_public_url()
    if not base:
        return ""
    return "%s/#ticket=%s" % (base, ticket_id)


# ── transport ───────────────────────────────────────────────────────────────

def _post_json(url, payload, timeout=8):
    if _test_hook is not None:
        return _test_hook(url, payload)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status


def enqueue(webhook_url, payload):
    """Kolejkuje wysyłkę. Nie rzuca wyjątków."""
    if not webhook_url:
        return
    _ensure_worker()
    try:
        _queue.put_nowait((webhook_url, payload, 0))
    except Exception:
        pass


def _ensure_worker():
    global _worker_started
    with _lock:
        if _worker_started:
            return
        _worker_started = True
    t = threading.Thread(target=_worker, daemon=True, name="teams-notify")
    t.start()


def _worker():
    while True:
        try:
            url, payload, attempt = _queue.get()
        except Exception:
            continue
        try:
            _post_json(url, payload)
        except Exception as e:
            if attempt < 2:
                delay = (attempt + 1) * 5
                threading.Timer(delay, lambda u=url, p=payload, a=attempt: _queue.put((u, p, a + 1))).start()
            else:
                print("[notify] webhook failed after retries: %s" % str(e)[:120], flush=True)
        finally:
            try:
                _queue.task_done()
            except Exception:
                pass


# ── payloady ────────────────────────────────────────────────────────────────

def _base_payload(event_type, tk, actor_name=""):
    return {
        "type": event_type,
        "number": tk.get("number") or "",
        "title": tk.get("title") or "",
        "ticket_type": tk.get("type") or "",
        "status": tk.get("status") or "",
        "priority": tk.get("priority") or "",
        "department": tk.get("department") or "",
        "project_ps": tk.get("project_ps") or "",
        "assignee": tk.get("assignee_name") or "",
        "due_date": tk.get("due_date") or "",
        "actor": actor_name,
        "url": ticket_link(tk.get("id") or ""),
        "ticket_id": tk.get("id") or "",
    }


def notify_assignment(ticket_id, actor_name=""):
    """Powiadomienie wykonawcy o przydzieleniu (webhook z jego profilu)."""
    try:
        conn = _conn()
        tk = dict(conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone() or {})
        conn.close()
        if not tk or not tk.get("assignee_id"):
            return
        conn = _conn()
        row = conn.execute(
            "SELECT teams_webhook, full_name, username FROM users WHERE id = ?",
            (tk["assignee_id"],)).fetchone()
        conn.close()
        if not row or not row["teams_webhook"]:
            return
        tk["assignee_name"] = row["full_name"] or row["username"] or ""
        payload = _base_payload("ticket_assigned", tk, actor_name)
        payload["text"] = "Przydzielono Ci zgłoszenie %s: %s" % (tk["number"], tk["title"])
        enqueue(row["teams_webhook"], payload)
    except Exception as e:
        print("[notify] assignment error: %s" % str(e)[:120], flush=True)


def notify_new_in_dept(ticket_id, actor_name=""):
    """Powiadomienie na webhook działu o nowym zgłoszeniu (gdy dept.notify_new)."""
    try:
        conn = _conn()
        tk = dict(conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone() or {})
        if not tk:
            conn.close()
            return
        dept = conn.execute(
            "SELECT webhook_url, notify_new FROM departments WHERE key = ?",
            (tk["department"],)).fetchone()
        conn.close()
        if not dept or not dept["webhook_url"] or not dept["notify_new"]:
            return
        payload = _base_payload("ticket_new_in_dept", tk, actor_name)
        payload["text"] = "Nowe zgłoszenie w dziale: %s — %s" % (tk["number"], tk["title"])
        enqueue(dept["webhook_url"], payload)
    except Exception as e:
        print("[notify] new_in_dept error: %s" % str(e)[:120], flush=True)


def overdue_digest(force=False):
    """Dzienny digest zaległych ticketów per wykonawca (z webhookiem).
    Wołany z wątku schedulera; force=True pomija kontrolę godziny/dnia."""
    conn = _conn()
    try:
        today = _dt.now().strftime("%Y-%m-%d")
        if not force:
            row = conn.execute(
                "SELECT value FROM app_state WHERE key = 'tickets_digest_last'").fetchone()
            if row and row[0] == today:
                return 0
        rows = conn.execute("""
            SELECT t.id, t.number, t.title, t.priority, t.status, t.department,
                   t.due_date, t.project_ps, u.id AS uid, u.teams_webhook,
                   u.full_name, u.username
            FROM tickets t
            JOIN users u ON u.id = t.assignee_id
            WHERE t.due_date != '' AND t.due_date < ?
              AND t.status IN ('new','in_progress','verification','on_hold')
              AND u.teams_webhook != '' AND u.is_active = 1
            ORDER BY u.id, t.due_date
        """, (today,)).fetchall()
        per_user = {}
        for r in rows:
            per_user.setdefault((r["uid"], r["teams_webhook"], r["full_name"] or r["username"]), []).append(dict(r))
        sent = 0
        for (uid, webhook, uname), items in per_user.items():
            lines = ["• %s — %s (termin: %s)" % (t["number"], t["title"], t["due_date"]) for t in items[:15]]
            first = items[0]
            payload = {
                "type": "tickets_overdue_digest",
                "assignee": uname,
                "count": len(items),
                "text": "Zaległe zgłoszenia (%d):\n%s" % (len(items), "\n".join(lines)),
                "tickets": [{
                    "number": t["number"], "title": t["title"], "due_date": t["due_date"],
                    "priority": t["priority"], "status": t["status"], "department": t["department"],
                    "url": ticket_link(t["id"]),
                } for t in items[:15]],
                "url": ticket_link(first["id"]),
            }
            enqueue(webhook, payload)
            sent += 1
        # dual-engine safe: UPDATE, a gdy nie ma wiersza — INSERT
        cur = conn.execute(
            "UPDATE app_state SET value = ? WHERE key = 'tickets_digest_last'", (today,))
        if cur.rowcount == 0:
            conn.execute(
                "INSERT INTO app_state (key, value) VALUES ('tickets_digest_last', ?)", (today,))
        conn.commit()
        return sent
    except Exception as e:
        print("[notify] digest error: %s" % str(e)[:150], flush=True)
        return 0
    finally:
        conn.close()


def _digest_scheduler():
    """Co godzinę sprawdza, czy wysłać digest (raz dziennie, po 7:00)."""
    time.sleep(120)  # init_db musi zdążyć utworzyć tabele ticketów (wyścig startowy)
    while True:
        try:
            now = _dt.now()
            if now.hour >= 7:
                overdue_digest()
        except Exception:
            pass
        time.sleep(3600)


def start_digest_scheduler():
    global _digest_started
    with _lock:
        if _digest_started:
            return
        _digest_started = True
    t = threading.Thread(target=_digest_scheduler, daemon=True, name="teams-digest")
    t.start()


def send_test(webhook_url, user_name=""):
    """Test webhooka z panelu administracji. Zwraca (ok, info)."""
    payload = {
        "type": "webhook_test",
        "text": "Test powiadomienia z Systemu Zgłoszeń (%s)" % _dt.now().strftime("%Y-%m-%d %H:%M"),
        "assignee": user_name,
        "url": "",
    }
    try:
        status = _post_json(webhook_url, payload)
        return True, "HTTP %s" % status
    except urllib.error.HTTPError as e:
        return False, "HTTP %s" % e.code
    except Exception as e:
        return False, str(e)[:150]
