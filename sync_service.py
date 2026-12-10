"""
sync_service.py — synchronizacja przyrostowa przez API (niezależna od silnika: SQLite <-> PostgreSQL).

Model (hub-and-spoke): serwer (SQLite albo PG) jest hubem, notebooki (SQLite) synchronizują się z nim.
  * Zmiany lokalne rejestrują wyzwalacze (triggery) w tabeli sync_log (seq rosnące, klucz wiersza, origin).
  * Zastosowanie zmian zdalnych na kliencie odbywa się z ctx='-' (wyzwalacze wyciszone — brak echa),
    na serwerze z ctx=<instance_id klienta> (zmiany trafiają do logu z origin=klient, więc inni klienci
    je pobiorą, a klient-źródło ich nie dostanie z powrotem).
  * Strategie wg tabeli: lww (nowszy updated_at/created wygrywa, usunięcie wygrywa z nieświeższą edycją),
    blob (niezmienne wiersze po UUID, dane pobierane tylko gdy brakuje), overwrite (kolejność nadejścia),
    union (słowniki list), users (tylko dopisywanie, nigdy hasła).
Poza zakresem v1: zuken_reworks (+zdjęcia; lokalne id całkowite), zuken_data_patches/issues, pliki Bazy wiedzy
(osobny mechanizm kb-sync), tabele pochodne Zuken (regenerowane z plików).
"""
import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime as _dt

import db_layer

SEQ_OVERLAP = 20          # ile ostatnich pozycji logu serwera pobrać ponownie (commit poza kolejnością w PG)
NO_ORIGIN = "__none__"


class Spec:
    def __init__(self, name, key, kind, blob=(), skip=(), only_keys=None):
        self.name, self.key, self.kind = name, key, kind
        self.blob, self.skip, self.only_keys = tuple(blob), tuple(skip), only_keys


SPECS = [
    Spec("records", "id", "lww"),
    Spec("solutions", "id", "lww"),
    Spec("photos", "id", "blob", blob=("data",)),
    Spec("documents", "id", "blob", blob=("data",)),
    Spec("solution_photos", "id", "blob", blob=("data",)),
    Spec("solution_documents", "id", "blob", blob=("data",)),
    Spec("defect_units", "uid", "lww", skip=("id",)),
    Spec("lists", "key", "union", only_keys=("lists",)),
    Spec("users", "id", "users"),
    Spec("zuken_glossary", "prefix", "overwrite"),
    Spec("zuken_controller_settings", "ps_code", "overwrite"),
]
BY_NAME = {s.name: s for s in SPECS}
ORDER = {s.name: i for i, s in enumerate(SPECS)}

_cols_cache = {}


def _now():
    return _dt.now().isoformat(timespec="seconds")


def _norm_ts(v):
    return (str(v or "").replace("T", " "))[:19]


def row_ts(row):
    for k in ("updated_at", "created", "created_at"):
        if row.get(k):
            return _norm_ts(row[k])
    return ""


# ═══════════════════════════════════════════════════════════════════
# STAN / INSTALACJA
# ═══════════════════════════════════════════════════════════════════
def get_ctl(conn, k, default=""):
    r = conn.execute("SELECT v FROM sync_ctl WHERE k = ?", (k,)).fetchone()
    return r[0] if r else default


def set_ctl(conn, k, v):
    conn.execute("INSERT OR REPLACE INTO sync_ctl (k, v) VALUES (?, ?)", (k, v))


def _raw(conn, sql):
    if hasattr(conn, "raw_execute"):
        conn.raw_execute(sql)
    else:
        conn.execute(sql)


def _table_cols(conn, table):
    key = (db_layer.ENGINE, table)
    c = _cols_cache.get(key)
    if c is None:
        c = [r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)]
        _cols_cache[key] = c
    return c


def _sqlite_triggers(table, key):
    when = "WHEN (SELECT v FROM sync_ctl WHERE k = 'ctx') != '-'"
    ts = "strftime('%Y-%m-%dT%H:%M:%S', 'now', 'localtime')"
    ctx = "(SELECT v FROM sync_ctl WHERE k = 'ctx')"
    out = []
    for suffix, ev, ref, op in (("i", "INSERT", "NEW", "u"), ("u", "UPDATE", "NEW", "u"), ("d", "DELETE", "OLD", "d")):
        out.append(
            "CREATE TRIGGER IF NOT EXISTS ru_sync_%s_%s AFTER %s ON %s %s BEGIN "
            "INSERT INTO sync_log (tbl, key, op, ts, origin) VALUES ('%s', %s.%s, '%s', %s, %s); END"
            % (table, suffix, ev, table, when, table, ref, key, op, ts, ctx))
    return out


def _pg_trigger(table, key):
    fn = ("CREATE OR REPLACE FUNCTION ru_sync_fn_%(t)s() RETURNS trigger AS $f$ "
          "DECLARE c text; "
          "BEGIN "
          "SELECT v INTO c FROM sync_ctl WHERE k = 'ctx'; "
          "IF c = '-' THEN RETURN NULL; END IF; "
          "IF TG_OP = 'DELETE' THEN "
          "INSERT INTO sync_log (tbl, key, op, ts, origin) VALUES ('%(t)s', OLD.%(k)s::text, 'd', "
          "to_char(now(), 'YYYY-MM-DD\"T\"HH24:MI:SS'), COALESCE(c, '')); "
          "ELSE "
          "INSERT INTO sync_log (tbl, key, op, ts, origin) VALUES ('%(t)s', NEW.%(k)s::text, 'u', "
          "to_char(now(), 'YYYY-MM-DD\"T\"HH24:MI:SS'), COALESCE(c, '')); "
          "END IF; RETURN NULL; END $f$ LANGUAGE plpgsql" % {"t": table, "k": key})
    trg = ("CREATE TRIGGER ru_sync_%(t)s AFTER INSERT OR UPDATE OR DELETE ON %(t)s "
           "FOR EACH ROW EXECUTE FUNCTION ru_sync_fn_%(t)s()" % {"t": table})
    return fn, trg


def install(conn=None):
    """Idempotentnie: tabele sync_log/sync_ctl, kolumny defect_units.uid/updated_at, wyzwalacze, seed logu."""
    own = conn is None
    if own:
        conn = db_layer.connect(_db_path())
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS sync_log ("
                     "seq INTEGER PRIMARY KEY AUTOINCREMENT, tbl TEXT NOT NULL, key TEXT NOT NULL, "
                     "op TEXT NOT NULL, ts TEXT, origin TEXT DEFAULT '')")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_log_tk ON sync_log (tbl, key)")
        conn.execute("CREATE TABLE IF NOT EXISTS sync_ctl (k TEXT PRIMARY KEY, v TEXT)")
        for k, v in (("ctx", ""), ("seeded", "0")):
            if not conn.execute("SELECT 1 FROM sync_ctl WHERE k = ?", (k,)).fetchone():
                set_ctl(conn, k, v)
        if not conn.execute("SELECT 1 FROM sync_ctl WHERE k = 'instance_id'").fetchone():
            set_ctl(conn, "instance_id", str(uuid.uuid4()))
        set_ctl(conn, "ctx", "")
        _ensure_defect_units_cols(conn)
        conn.commit()
        pg = db_layer.is_pg()
        for sp in SPECS:
            if pg:
                fn, trg = _pg_trigger(sp.name, sp.key)
                _raw(conn, fn)
                if not conn.execute("SELECT 1 FROM pg_trigger WHERE tgname = ?", ("ru_sync_" + sp.name,)).fetchone():
                    _raw(conn, trg)
            else:
                for sql in _sqlite_triggers(sp.name, sp.key):
                    conn.execute(sql)
        conn.commit()
        if get_ctl(conn, "seeded") != "1":
            seed(conn)
            set_ctl(conn, "seeded", "1")
            conn.commit()
    finally:
        if own:
            conn.close()


def _db_path():
    import app
    return app.DB_PATH


def _ensure_defect_units_cols(conn):
    cols = _table_cols_fresh(conn, "defect_units")
    if not cols:
        return
    if "uid" not in cols:
        conn.execute("ALTER TABLE defect_units ADD COLUMN uid TEXT")
    if "updated_at" not in cols:
        conn.execute("ALTER TABLE defect_units ADD COLUMN updated_at TEXT")
        conn.execute("UPDATE defect_units SET updated_at = COALESCE(created, '')")
    _cols_cache.pop((db_layer.ENGINE, "defect_units"), None)
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_defect_units_uid ON defect_units (uid)")
    for (rid,) in conn.execute("SELECT id FROM defect_units WHERE uid IS NULL OR uid = ''").fetchall():
        conn.execute("UPDATE defect_units SET uid = ?, updated_at = COALESCE(updated_at, created, '') WHERE id = ?",
                     (str(uuid.uuid4()), rid))
    conn.execute("UPDATE defect_units SET updated_at = COALESCE(created, '') WHERE updated_at IS NULL")


def _table_cols_fresh(conn, table):
    return [r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)]


def seed(conn):
    """Wpisuje do logu wszystkie istniejące wiersze (pierwszy pełny eksport)."""
    now = _now()
    for sp in SPECS:
        where = ""
        if sp.only_keys:
            where = " WHERE %s IN (%s)" % (sp.key, ",".join("'%s'" % k for k in sp.only_keys))
        conn.execute("INSERT INTO sync_log (tbl, key, op, ts, origin) "
                     "SELECT '%s', %s, 'u', ?, '' FROM %s%s" % (sp.name, sp.key, sp.name, where), (now,))


def instance_id(conn):
    return get_ctl(conn, "instance_id")


def reset_identity(conn):
    """Po sklonowaniu bazy na inną maszynę: nowy identyfikator instancji, kursory od zera, ponowny seed."""
    set_ctl(conn, "instance_id", str(uuid.uuid4()))
    conn.execute("DELETE FROM sync_ctl WHERE k LIKE 'push:%' OR k LIKE 'pull:%'")
    conn.execute("DELETE FROM sync_log")
    seed(conn)
    conn.commit()


# ═══════════════════════════════════════════════════════════════════
# KODOWANIE
# ═══════════════════════════════════════════════════════════════════
def enc(v):
    if isinstance(v, (bytes, bytearray, memoryview)):
        return {"$b": base64.b64encode(bytes(v)).decode("ascii")}
    return v


def dec(v):
    if isinstance(v, dict) and "$b" in v:
        return base64.b64decode(v["$b"])
    return v


def _fetch(conn, sp, key):
    r = conn.execute("SELECT * FROM %s WHERE %s = ?" % (sp.name, sp.key), (key,)).fetchone()
    return dict(r) if r else None


def _tombstone(conn, table, key):
    r = conn.execute("SELECT deleted_at FROM sync_tombstones WHERE table_name = ? AND row_id = ?",
                     (table, str(key))).fetchone()
    return _norm_ts(r[0]) if r else ""


# ═══════════════════════════════════════════════════════════════════
# EKSPORT ZMIAN
# ═══════════════════════════════════════════════════════════════════
def max_seq(conn):
    return conn.execute("SELECT COALESCE(MAX(seq), 0) FROM sync_log").fetchone()[0]


def build_change(conn, sp, key, strip_blobs=True, ts_hint=None):
    row = _fetch(conn, sp, key)
    if row is None:
        at = _tombstone(conn, sp.name, key) or _norm_ts(ts_hint) or _norm_ts(_now())
        return {"t": sp.name, "k": key, "op": "d", "at": at}
    for c in sp.skip:
        row.pop(c, None)
    ch = {"t": sp.name, "k": key, "op": "u"}
    if strip_blobs and sp.blob:
        for c in sp.blob:
            row.pop(c, None)
        ch["nodata"] = True
    ch["row"] = {k: enc(v) for k, v in row.items()}
    return ch


def export_changes(conn, since, exclude_origin=None, max_rows=500, max_bytes=3_000_000, strip_blobs=True):
    """Zmiany z logu z seq > since (ostatni stan każdego wiersza). Zwraca {changes, cursor, more}."""
    snap = max_seq(conn)
    ex = exclude_origin or NO_ORIGIN
    ents = conn.execute(
        "SELECT tbl, key, MAX(seq) AS s FROM sync_log WHERE seq > ? AND seq <= ? AND origin <> ? "
        "GROUP BY tbl, key ORDER BY s LIMIT ?", (int(since), snap, ex, int(max_rows) + 1)).fetchall()
    changes, size, last = [], 0, int(since)
    more = len(ents) > max_rows
    for tbl, key, s in ents[:max_rows]:
        sp = BY_NAME.get(tbl)
        if not sp or (sp.only_keys and key not in sp.only_keys):
            last = s
            continue
        ch = build_change(conn, sp, key, strip_blobs=strip_blobs)
        sz = len(json.dumps(ch, ensure_ascii=False))
        if changes and size + sz > max_bytes:
            more = True
            break
        changes.append(ch)
        size += sz
        last = s
    if not more:
        last = max(last, snap)
    return {"changes": changes, "cursor": last, "more": more, "instance": instance_id(conn)}


def fetch_rows(conn, table, keys, max_bytes=6_000_000):
    """Pełne wiersze (z danymi BLOB) dla podanych kluczy; przy przekroczeniu limitu zwraca resztę w 'rest'."""
    sp = BY_NAME[table]
    out, size, rest = [], 0, []
    for i, k in enumerate(keys):
        ch = build_change(conn, sp, k, strip_blobs=False)
        sz = len(json.dumps(ch))
        if out and size + sz > max_bytes:
            rest = list(keys[i:])
            break
        out.append(ch)
        size += sz
    return {"changes": out, "rest": rest}


# ═══════════════════════════════════════════════════════════════════
# STOSOWANIE ZMIAN
# ═══════════════════════════════════════════════════════════════════
def _same(local, row, cols):
    for c in cols:
        a, b = local.get(c), row.get(c)
        if isinstance(a, memoryview):
            a = bytes(a)
        if (a if a is not None else "") != (b if b is not None else ""):
            return False
    return True


def _insert(conn, sp, row):
    cols = [c for c in _table_cols(conn, sp.name) if c in row and c not in sp.skip]
    conn.execute("INSERT INTO %s (%s) VALUES (%s)" % (sp.name, ", ".join(_q(c) for c in cols),
                                                     ", ".join("?" for _ in cols)), tuple(row[c] for c in cols))


def _update(conn, sp, key, row):
    cols = [c for c in _table_cols(conn, sp.name) if c in row and c != sp.key and c not in sp.skip]
    if cols:
        conn.execute("UPDATE %s SET %s WHERE %s = ?" % (sp.name, ", ".join("%s = ?" % _q(c) for c in cols), sp.key),
                     tuple(row[c] for c in cols) + (key,))


def _q(c):
    return '"%s"' % c if c != c.lower() else c


def _rep(report, table, what, n=1):
    d = report.setdefault("tables", {}).setdefault(table, {})
    d[what] = d.get(what, 0) + n


def _conflict(report, table, key, kept, **kw):
    cf = report.setdefault("conflicts", [])
    if len(cf) < 100:
        cf.append(dict(table=table, key=key, kept=kept, **kw))


def _merge_defect_units(local, row):
    """Przy LWW całego wiersza scala repaired_units (JSON): napraw per egzemplarz nie gubimy."""
    try:
        a = json.loads(local.get("repaired_units") or "{}")
        b = json.loads(row.get("repaired_units") or "{}")
    except Exception:
        return row
    if not isinstance(a, dict) or not isinstance(b, dict) or not (a or b):
        return row
    newer_is_remote = row_ts(row) > row_ts(local)
    merged = dict(a) if newer_is_remote else dict(b)
    merged.update(b if newer_is_remote else a)
    row = dict(row)
    row["repaired_units"] = json.dumps(merged, ensure_ascii=False)
    return row


def _apply_lww(conn, sp, ch, report):
    key = ch["k"]
    local = _fetch(conn, sp, key)
    if ch["op"] == "u":
        row = {k: dec(v) for k, v in ch["row"].items()}
        rts = row_ts(row)
        tomb = _tombstone(conn, sp.name, key)
        if local is None:
            if tomb and tomb >= rts:
                _rep(report, sp.name, "skipped_deleted")
                return
            _insert(conn, sp, row)
            if tomb:
                conn.execute("DELETE FROM sync_tombstones WHERE table_name = ? AND row_id = ?", (sp.name, str(key)))
            _rep(report, sp.name, "added")
            return
        cols = [c for c in row if c in _table_cols(conn, sp.name) and c != sp.key and c not in sp.skip]
        if _same(local, row, cols):
            return
        lts = row_ts(local)
        if rts > lts:
            if sp.name == "defect_units":
                row = _merge_defect_units(local, row)
            _update(conn, sp, key, row)
            _rep(report, sp.name, "updated")
            _conflict(report, sp.name, key, "remote", remote_ts=rts, local_ts=lts)
        else:
            if sp.name == "defect_units":
                merged = _merge_defect_units(local, row)
                if merged.get("repaired_units") != (local.get("repaired_units") or ""):
                    conn.execute("UPDATE defect_units SET repaired_units = ? WHERE uid = ?",
                                 (merged["repaired_units"], key))
                    _rep(report, sp.name, "merged_repairs")
            _rep(report, sp.name, "kept_local")
            _conflict(report, sp.name, key, "local", remote_ts=rts, local_ts=lts)
    else:
        at = _norm_ts(ch.get("at"))
        if local is not None:
            if row_ts(local) <= at:
                conn.execute("DELETE FROM %s WHERE %s = ?" % (sp.name, sp.key), (key,))
                _rep(report, sp.name, "deleted")
            else:
                _rep(report, sp.name, "kept_local")
                _conflict(report, sp.name, key, "local", remote_ts=at, local_ts=row_ts(local), note="delete-vs-edit")
                return
        conn.execute("INSERT OR REPLACE INTO sync_tombstones (table_name, row_id, deleted_at) VALUES (?, ?, ?)",
                     (sp.name, str(key), at))


def _apply_blob(conn, sp, ch, report):
    key = ch["k"]
    local = _fetch(conn, sp, key) if ch["op"] == "u" else None
    if ch["op"] == "u":
        if local is not None:
            return
        if _tombstone(conn, sp.name, key):
            _rep(report, sp.name, "skipped_deleted")
            return
        if ch.get("nodata"):
            report.setdefault("need", []).append([sp.name, key])
            return
        _insert(conn, sp, {k: dec(v) for k, v in ch["row"].items()})
        _rep(report, sp.name, "added")
    else:
        at = _norm_ts(ch.get("at"))
        conn.execute("DELETE FROM %s WHERE %s = ?" % (sp.name, sp.key), (key,))
        conn.execute("INSERT OR REPLACE INTO sync_tombstones (table_name, row_id, deleted_at) VALUES (?, ?, ?)",
                     (sp.name, str(key), at))
        _rep(report, sp.name, "deleted")


def _apply_overwrite(conn, sp, ch, report):
    if ch["op"] != "u":
        return
    key = ch["k"]
    row = {k: dec(v) for k, v in ch["row"].items()}
    local = _fetch(conn, sp, key)
    if local is None:
        _insert(conn, sp, row)
        _rep(report, sp.name, "added")
        return
    cols = [c for c in row if c in _table_cols(conn, sp.name) and c != sp.key]
    if not _same(local, row, cols):
        _update(conn, sp, key, row)
        _rep(report, sp.name, "updated")


def _apply_users(conn, sp, ch, report):
    if ch["op"] != "u":
        return
    row = {k: dec(v) for k, v in ch["row"].items()}
    if _fetch(conn, sp, ch["k"]) is not None:
        return
    dup = conn.execute("SELECT id FROM users WHERE username = ?", (row.get("username"),)).fetchone()
    if dup:
        _conflict(report, "users", ch["k"], "local", note="username istnieje z innym id", username=row.get("username"))
        return
    _insert(conn, sp, row)
    _rep(report, "users", "added")


def _apply_union(conn, sp, ch, report):
    if ch["op"] != "u" or ch["k"] not in (sp.only_keys or (ch["k"],)):
        return
    row = {k: dec(v) for k, v in ch["row"].items()}
    try:
        new_lists = json.loads(row.get("value") or "{}")
    except Exception:
        return
    cur = _fetch(conn, sp, ch["k"])
    try:
        cur_lists = json.loads(cur["value"]) if cur else {}
    except Exception:
        cur_lists = {}
    changed = [0]

    def union(a, b):
        if isinstance(a, list) and isinstance(b, list):
            for item in b:
                if item not in a:
                    a.append(item)
                    changed[0] += 1
            return a
        if isinstance(a, dict) and isinstance(b, dict):
            for k, v in b.items():
                if k in a:
                    a[k] = union(a[k], v)
                else:
                    a[k] = v
                    changed[0] += 1
            return a
        return a

    cur_lists = union(cur_lists, new_lists) if isinstance(cur_lists, dict) and isinstance(new_lists, dict)         else cur_lists
    changed = changed[0]
    if changed or cur is None:
        conn.execute("INSERT OR REPLACE INTO lists (key, value) VALUES (?, ?)",
                     (ch["k"], json.dumps(cur_lists)))
        _rep(report, "lists", "merged_items", changed)


_HANDLERS = {"lww": _apply_lww, "blob": _apply_blob, "overwrite": _apply_overwrite,
             "users": _apply_users, "union": _apply_union}


def apply_changes(conn, changes, ctx=None):
    """Stosuje zmiany. ctx=None -> wyciszone wyzwalacze (klient pobiera); ctx=<id instancji> -> logowane z origin."""
    report = {}
    set_ctl(conn, "ctx", "-" if ctx is None else str(ctx))
    try:
        order = sorted(range(len(changes)), key=lambda i: (ORDER.get(changes[i].get("t"), 99), i))
        for i in order:
            ch = changes[i]
            sp = BY_NAME.get(ch.get("t"))
            if not sp or "k" not in ch:
                continue
            _HANDLERS[sp.kind](conn, sp, ch, report)
        _cleanup_orphans(conn, report)
    finally:
        set_ctl(conn, "ctx", "")
    return report


def _cleanup_orphans(conn, report):
    n = 0
    for sql in (
        "DELETE FROM photos WHERE record_id NOT IN (SELECT id FROM records)",
        "DELETE FROM documents WHERE record_id NOT IN (SELECT id FROM records)",
        "DELETE FROM solutions WHERE record_id NOT IN (SELECT id FROM records)",
        "DELETE FROM solution_photos WHERE solution_id NOT IN (SELECT id FROM solutions)",
        "DELETE FROM solution_documents WHERE solution_id NOT IN (SELECT id FROM solutions)",
    ):
        cur = conn.execute(sql)
        if cur.rowcount and cur.rowcount > 0:
            n += cur.rowcount
    if n:
        report["orphans_removed"] = report.get("orphans_removed", 0) + n


def merge_reports(a, b):
    for t, d in (b.get("tables") or {}).items():
        for k, v in d.items():
            _rep(a, t, k, v)
    a.setdefault("conflicts", []).extend(b.get("conflicts") or [])
    a["conflicts"] = a["conflicts"][:100]
    for k in ("orphans_removed",):
        if b.get(k):
            a[k] = a.get(k, 0) + b[k]
    return a


# ═══════════════════════════════════════════════════════════════════
# KLIENT HTTP
# ═══════════════════════════════════════════════════════════════════
def _http(method, url, token=None, body=None, timeout=180):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        msg = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError("HTTP %s %s: %s" % (e.code, url, msg))


def login(base, username, password):
    r = _http("POST", base + "/api/auth/login", body={"username": username, "password": password})
    if not r.get("token"):
        raise RuntimeError("Logowanie do serwera synchronizacji nie powiodło się")
    return r["token"]


def sync_once(conn, base, username, password, max_bytes=3_000_000, log=print, token=None):
    """Push lokalnych zmian, potem pull zmian serwera. conn: połączenie z lokalną bazą (po install())."""
    base = base.rstrip("/")
    if not token:
        token = login(base, username, password)
    me = instance_id(conn)
    info = _http("GET", base + "/api/sync/info", token)
    if info.get("instance_id") == me:
        raise RuntimeError("Serwer i klient mają ten sam instance_id (sklonowana baza?) — użyj reset_identity")
    rep = {"pushed": 0, "pulled": 0, "peer": base}
    total = {}

    # --- PUSH ---
    pk = "push:" + base
    cursor = int(get_ctl(conn, pk, "0") or 0)
    while True:
        ex = export_changes(conn, cursor, exclude_origin=None, max_bytes=max_bytes)
        if ex["changes"]:
            r = _http("POST", base + "/api/sync/push", token, {"instance": me, "changes": ex["changes"]})
            merge_reports(total, r.get("report") or {})
            need = r.get("need") or []
            by_t = {}
            for t, k in need:
                by_t.setdefault(t, []).append(k)
            for t, keys in by_t.items():
                todo = list(keys)
                while todo:
                    full = fetch_rows(conn, t, todo[:20], max_bytes=max_bytes)
                    r2 = _http("POST", base + "/api/sync/push", token, {"instance": me, "changes": full["changes"]})
                    merge_reports(total, r2.get("report") or {})
                    todo = full["rest"] + todo[20:]
            rep["pushed"] += len(ex["changes"])
        cursor = ex["cursor"]
        set_ctl(conn, pk, str(cursor))
        conn.commit()
        if not ex["more"]:
            break

    # --- PULL ---
    lk = "pull:" + base
    saved = int(get_ctl(conn, lk, "0") or 0)
    cursor = max(0, saved - SEQ_OVERLAP)
    while True:
        q = urllib.parse.urlencode({"since": cursor, "exclude": me, "max_bytes": max_bytes})
        r = _http("GET", base + "/api/sync/changes?" + q, token)
        rp = apply_changes(conn, r["changes"], ctx=None)
        need = rp.pop("need", [])
        merge_reports(total, rp)
        by_t = {}
        for t, k in need:
            by_t.setdefault(t, []).append(k)
        for t, keys in by_t.items():
            todo = keys
            while todo:
                fr = _http("POST", base + "/api/sync/fetch", token, {"table": t, "keys": todo[:50]})
                rp2 = apply_changes(conn, fr["changes"], ctx=None)
                merge_reports(total, rp2)
                todo = todo[50:] + (fr.get("rest") or [])
        rep["pulled"] += len(r["changes"])
        cursor = r["cursor"]
        set_ctl(conn, lk, str(cursor))
        conn.commit()
        if not r["more"]:
            break
    rep["report"] = total
    set_ctl(conn, "last_run", json.dumps({"at": _now(), "peer": base, "pushed": rep["pushed"],
                                          "pulled": rep["pulled"]}))
    conn.commit()
    return rep


def status(conn):
    peers = {}
    for k, v in conn.execute("SELECT k, v FROM sync_ctl WHERE k LIKE 'push:%' OR k LIKE 'pull:%'").fetchall():
        kind, peer = k.split(":", 1)
        peers.setdefault(peer, {})[kind] = int(v or 0)
    last = get_ctl(conn, "last_run", "")
    try:
        last = json.loads(last) if last else None
    except Exception:
        last = None
    return {"instance_id": instance_id(conn), "engine": "postgres" if db_layer.is_pg() else "sqlite",
            "log_max_seq": max_seq(conn), "peers": peers, "last_run": last}
