"""
db_layer.py — warstwa zgodności SQLite / PostgreSQL.

Silnik wybierany przez RU_DB_ENGINE (sqlite|postgres) albo DB_ENGINE w config.json;
adres PG przez RU_DATABASE_URL albo DATABASE_URL (secrets.json).

SQLite (domyślnie, notebook / standalone): zwykłe sqlite3 z row_factory=Row — bez zmian.
PostgreSQL (serwer): połączenia z puli psycopg, wrapper z API zbliżonym do sqlite3
(execute/cursor/fetch*/lastrowid/rowcount/Row), automatyczne tłumaczenie dialektu SQL:
  ? -> %s, INSERT OR REPLACE/IGNORE -> ON CONFLICT, datetime('now'), GLOB, json_extract,
  IFNULL/INSTR, LIKE -> ILIKE, COLLATE NOCASE (kolacja ICU), PRAGMA (emulacja table_info),
  DDL (AUTOINCREMENT/BLOB/REAL/INTEGER), RETURNING id dla lastrowid,
  SAVEPOINT na każde zapytanie (błąd zapytania nie zatruwa transakcji jak w SQLite).
"""

import os
import re
import sqlite3

ENGINE = (os.environ.get("RU_DB_ENGINE") or "sqlite").strip().lower()
DATABASE_URL = (os.environ.get("RU_DATABASE_URL") or "").strip()
POOL_MAX = int(os.environ.get("RU_PG_POOL_MAX") or 20)
# RU_PG_SAVEPOINTS: "1" (domyślnie) = SAVEPOINT tylko dla zapisów/DDL (SELECT nie obciąża łącza),
# "all" = także dla SELECT w transakcji z zapisami (tryb diagnostyczny), "0" = wyłączone
_SP_MODE = os.environ.get("RU_PG_SAVEPOINTS", "1").lower()
USE_SAVEPOINTS = _SP_MODE != "0"
SP_ALL = _SP_MODE == "all"

# Kolumny z wielkimi literami w nazwie (PG zwija niecytowane do małych) — cytowane automatycznie
MIXED_CASE_COLUMNS = (
    "opisProblem", "opisProblem_en", "opisProblem_de",
    "opisNaprawa", "opisNaprawa_en", "opisNaprawa_de",
)

# Cel konfliktu dla INSERT OR REPLACE, gdy ma być inny niż klucz główny
CONFLICT_TARGETS = {}

OperationalError = sqlite3.OperationalError
IntegrityError = sqlite3.IntegrityError

_pool = None
_meta_cache = {}


def configure(cfg=None):
    """Ustawia silnik z config.json (zmienne środowiskowe mają pierwszeństwo)."""
    global ENGINE, DATABASE_URL
    cfg = cfg or {}
    if not os.environ.get("RU_DB_ENGINE") and cfg.get("DB_ENGINE"):
        ENGINE = str(cfg["DB_ENGINE"]).strip().lower()
    if not os.environ.get("RU_DATABASE_URL") and cfg.get("DATABASE_URL"):
        DATABASE_URL = str(cfg["DATABASE_URL"]).strip()


def is_pg():
    return ENGINE in ("postgres", "postgresql", "pg")


# ═══════════════════════════════════════════════════════════════════
# SQLite
# ═══════════════════════════════════════════════════════════════════
def connect_sqlite(path):
    """Zawsze SQLite (pliki kopii, paczki synchronizacyjne) — niezależnie od silnika."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def connect(path=None, wal=False):
    """Połączenie z bazą główną aplikacji (SQLite lub PostgreSQL)."""
    if is_pg():
        return _pg_connect()
    conn = connect_sqlite(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL;")
    return conn


# ═══════════════════════════════════════════════════════════════════
# Tokenizacja i tłumaczenie SQL (SQLite -> PostgreSQL)
# ═══════════════════════════════════════════════════════════════════
def _split_segments(sql):
    """Dzieli SQL na (czy_kod, tekst): kod vs literały/komentarze/identyfikatory cytowane."""
    segs, i, n, start = [], 0, len(sql), 0
    while i < n:
        c = sql[i]
        if c == "'" or c == '"':
            if i > start:
                segs.append((True, sql[start:i]))
            j = i + 1
            while j < n:
                if sql[j] == c:
                    if j + 1 < n and sql[j + 1] == c:
                        j += 2
                        continue
                    break
                j += 1
            segs.append((False, sql[i:j + 1]))
            i = start = j + 1
        elif c == "-" and sql.startswith("--", i):
            if i > start:
                segs.append((True, sql[start:i]))
            j = sql.find("\n", i)
            j = n if j < 0 else j
            segs.append((False, sql[i:j]))
            i = start = j
        elif c == "/" and sql.startswith("/*", i):
            if i > start:
                segs.append((True, sql[start:i]))
            j = sql.find("*/", i + 2)
            j = n if j < 0 else j + 2
            segs.append((False, sql[i:j]))
            i = start = j
        else:
            i += 1
    if start < n:
        segs.append((True, sql[start:]))
    return segs


def split_statements(script):
    """Dzieli skrypt SQL na pojedyncze instrukcje (średnik poza literałami)."""
    out, cur = [], []
    for is_code, txt in _split_segments(script):
        if not is_code:
            cur.append(txt)
            continue
        parts = txt.split(";")
        for k, p in enumerate(parts):
            cur.append(p)
            if k < len(parts) - 1:
                s = "".join(cur).strip()
                if s:
                    out.append(s)
                cur = []
    s = "".join(cur).strip()
    if s:
        out.append(s)
    return [s for s in out if re.sub(r"--[^\n]*", "", s).strip()]


_RE_DT_NOW = re.compile(r"\bdatetime\(\s*'now'\s*\)", re.I)
_RE_DATE_NOW = re.compile(r"\bdate\(\s*'now'\s*\)", re.I)
_RE_JSON_EXTRACT = re.compile(r"\bjson_extract\(\s*([\w.]+)\s*,\s*'\$\.(\w+)'\s*\)", re.I)
_RE_GLOB = re.compile(r"([\w.]+)\s+GLOB\s+'((?:[^']|'')*)'", re.I)
_RE_LIKE = re.compile(r"(?<![A-Za-z_])LIKE\b", re.I)
_RE_IFNULL = re.compile(r"\bIFNULL\s*\(", re.I)
_RE_INSTR = re.compile(r"\bINSTR\s*\(", re.I)
_RE_NOCASE = re.compile(r"\bCOLLATE\s+NOCASE\b", re.I)
_RE_OR_REPLACE = re.compile(r"\bINSERT\s+OR\s+REPLACE\s+INTO\b", re.I)
_RE_OR_IGNORE = re.compile(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", re.I)
_RE_MIXED = re.compile(r"(?<![\w\"])(" + "|".join(
    sorted(MIXED_CASE_COLUMNS, key=len, reverse=True)) + r")(?![\w\"])")
_RE_INSERT_TABLE = re.compile(
    r"^\s*INSERT\s+INTO\s+(\w+)\s*(\(([^)]*)\))?", re.I)
_RE_RETURNING = re.compile(r"\bRETURNING\b", re.I)
_RE_ON_CONFLICT = re.compile(r"\bON\s+CONFLICT\b", re.I)

_DDL_FK = re.compile(
    r",?\s*FOREIGN\s+KEY\s*\([^)]*\)\s*REFERENCES\s+\w+\s*\([^)]*\)"
    r"(?:\s+ON\s+(?:DELETE|UPDATE)\s+(?:CASCADE|SET\s+NULL|SET\s+DEFAULT|RESTRICT|NO\s+ACTION))*", re.I)
_DDL_PK_AUTO = re.compile(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", re.I)
_DDL_AUTO = re.compile(r"\bAUTOINCREMENT\b", re.I)
_DDL_BLOB = re.compile(r"\bBLOB\b", re.I)
_DDL_REAL = re.compile(r"\bREAL\b", re.I)
_DDL_INT = re.compile(r"\bINTEGER\b", re.I)


def _glob_to_regex(g):
    g = g.replace("''", "'")
    out, i = ["^"], 0
    while i < len(g):
        c = g[i]
        if c == "*":
            out.append(".*")
        elif c == "?":
            out.append(".")
        elif c == "[":
            j = g.find("]", i + 1)
            if j < 0:
                out.append("\\[")
            else:
                body = g[i + 1:j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body + "]")
                i = j
        elif c in ".+(){}|^$\\":
            out.append("\\" + c)
        else:
            out.append(c)
        i += 1
    out.append("$")
    return "".join(out).replace("'", "''")


def _fix_code(code, ddl):
    code = _RE_IFNULL.sub("COALESCE(", code)
    code = _RE_INSTR.sub("strpos(", code)
    code = _RE_NOCASE.sub("COLLATE nocase", code)
    code = _RE_LIKE.sub("ILIKE", code)
    code = _RE_MIXED.sub(r'"\1"', code)
    if ddl:
        code = _DDL_FK.sub("", code)
        code = _DDL_PK_AUTO.sub("BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY", code)
        code = _DDL_AUTO.sub("", code)
        code = _DDL_BLOB.sub("BYTEA", code)
        code = _DDL_REAL.sub("DOUBLE PRECISION", code)
        code = _DDL_INT.sub("BIGINT", code)
    return code


def _meta(conn):
    """Cache metadanych katalogu: tabele z id-identity i klucze główne."""
    m = _meta_cache.get("m")
    if m is None:
        m = {"identity": set(), "pk": {}, "cols": {}}
        with conn._raw.cursor() as c:
            c.execute("SELECT table_name FROM information_schema.columns WHERE table_schema='public'"
                      " AND column_name='id' AND is_identity='YES'")
            m["identity"] = {r[0] for r in c.fetchall()}
            c.execute(
                "SELECT t.relname, a.attname FROM pg_index i"
                " JOIN pg_class t ON t.oid=i.indrelid JOIN pg_namespace n ON n.oid=t.relnamespace"
                " JOIN pg_attribute a ON a.attrelid=t.oid AND a.attnum = ANY(i.indkey)"
                " WHERE i.indisprimary AND n.nspname='public' ORDER BY t.relname, array_position(i.indkey, a.attnum)")
            for t, col in c.fetchall():
                m["pk"].setdefault(t, []).append(col)
        _meta_cache["m"] = m
    return m


def invalidate_meta():
    _meta_cache.pop("m", None)
    _tcache.clear()


_tcache = {}


def translate(sql, params_given, conn=None):
    """Zwraca (sql_pg, info) z cache (czyszczony przy DDL). info: {'replace','ignore','table','returning'}."""
    key = (sql, bool(params_given))
    hit = _tcache.get(key)
    if hit is None:
        hit = _translate(sql, params_given, conn)
        if len(_tcache) < 5000:
            _tcache[key] = hit
    return hit[0], dict(hit[1])


def _translate(sql, params_given, conn=None):
    s = sql
    s = _RE_DT_NOW.sub("to_char(timezone('utc', now()), 'YYYY-MM-DD HH24:MI:SS')", s)
    s = _RE_DATE_NOW.sub("to_char(timezone('utc', now()), 'YYYY-MM-DD')", s)
    s = _RE_JSON_EXTRACT.sub(r"((\1)::jsonb ->> '\2')", s)
    s = _RE_GLOB.sub(lambda m: "%s ~ '%s'" % (m.group(1), _glob_to_regex(m.group(2))), s)
    head = s.lstrip()[:20].upper()
    ddl = head.startswith("CREATE TABLE") or head.startswith("ALTER TABLE")
    info = {"replace": False, "ignore": False, "table": None}
    parts = []
    for is_code, txt in _split_segments(s):
        if is_code:
            txt = _fix_code(txt, ddl)
            if params_given:
                txt = txt.replace("%", "%%").replace("?", "%s")
        elif params_given and not txt.startswith("--") and not txt.startswith("/*"):
            txt = txt.replace("%", "%%")
        parts.append(txt)
    s = "".join(parts)
    if _RE_OR_REPLACE.search(s):
        info["replace"] = True
        s = _RE_OR_REPLACE.sub("INSERT INTO", s, count=1)
    elif _RE_OR_IGNORE.search(s):
        info["ignore"] = True
        s = _RE_OR_IGNORE.sub("INSERT INTO", s, count=1)
    m = _RE_INSERT_TABLE.match(s)
    if m:
        info["table"] = m.group(1)
        tail_sc = ""
        body = s.rstrip()
        if body.endswith(";"):
            body, tail_sc = body[:-1], ";"
        if info["ignore"] and not _RE_ON_CONFLICT.search(body):
            body += " ON CONFLICT DO NOTHING"
        elif info["replace"] and conn is not None:
            meta = _meta(conn)
            t = m.group(1)
            target = CONFLICT_TARGETS.get(t) or meta["pk"].get(t) or []
            cols = [c.strip().strip('"') for c in m.group(3).split(",")] if m.group(3) else \
                _table_columns(conn, t)
            upd = [c for c in cols if c not in target]
            if target:
                body += " ON CONFLICT (%s) DO %s" % (
                    ", ".join(_q(c) for c in target),
                    ("UPDATE SET " + ", ".join("%s = EXCLUDED.%s" % (_q(c), _q(c)) for c in upd))
                    if upd else "NOTHING")
            else:
                body += " ON CONFLICT DO NOTHING"
        if conn is not None and info["table"] in _meta(conn)["identity"] \
                and not _RE_RETURNING.search(body):
            body += " RETURNING id"
            info["returning"] = True
        s = body + tail_sc
    return s, info


def _q(c):
    return '"%s"' % c if (c != c.lower() or not re.fullmatch(r"\w+", c)) else c


def _table_columns(conn, table):
    with conn._raw.cursor() as c:
        c.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public'"
                  " AND table_name=%s ORDER BY ordinal_position", (table,))
        return [r[0] for r in c.fetchall()]


# ═══════════════════════════════════════════════════════════════════
# PostgreSQL: wiersz, kursor, połączenie, pula
# ═══════════════════════════════════════════════════════════════════
class Row(tuple):
    """Odpowiednik sqlite3.Row: indeks liczbowy, nazwa (bez wielkości liter), keys()."""
    def __new__(cls, values, cols, idx):
        r = tuple.__new__(cls, values)
        r._cols = cols
        r._idx = idx
        return r

    def __getitem__(self, k):
        if isinstance(k, str):
            try:
                return tuple.__getitem__(self, self._idx[k.lower()])
            except KeyError:
                raise IndexError("No item with that key")
        return tuple.__getitem__(self, k)

    def keys(self):
        return list(self._cols)


def _row_factory(cursor):
    desc = cursor.description
    if not desc:
        return lambda values: tuple(values)
    cols = [d.name for d in desc]
    idx = {c.lower(): i for i, c in enumerate(cols)}
    return lambda values: Row(values, cols, idx)


def _map_error(e):
    import psycopg
    msg = str(e)
    if isinstance(e, psycopg.errors.IntegrityError):
        return sqlite3.IntegrityError(msg)
    if isinstance(e, (psycopg.errors.ProgrammingError, psycopg.errors.OperationalError,
                      psycopg.errors.DataError)):
        return sqlite3.OperationalError(msg)
    return sqlite3.DatabaseError(msg)


_PRAGMA_RE = re.compile(r"^\s*PRAGMA\s+(?:(\w+)\.)?(\w+)\s*(?:\(\s*([\w\"]+)\s*\))?\s*(?:=\s*\w+)?\s*;?\s*$", re.I)


def _sanitize_params(params):
    """PostgreSQL nie akceptuje bajtow NUL (0x00) w polach text — ekstrakty PDF/DOCX/MSG
    potrafia je zawierac (SQLite je tolerowal). Czyscimy wylacznie str; bytes (bytea)
    i inne typy zostaja nietkniete."""
    if not params:
        return params
    out = []
    for p in params:
        if isinstance(p, str) and "\x00" in p:
            out.append(p.replace("\x00", ""))
        else:
            out.append(p)
    return out


class PGCursor:
    def __init__(self, conn):
        self._c = conn
        self._cur = None
        self._rows = None
        self._pos = 0
        self.lastrowid = None
        self.rowcount = -1
        self.description = None
        self.arraysize = 1

    # -- wykonanie --
    def _canned(self, cols, rows):
        idx = {c.lower(): i for i, c in enumerate(cols)}
        self._rows = [Row(r, cols, idx) for r in rows]
        self._pos = 0
        self._cur = None
        self.rowcount = len(self._rows)
        self.description = tuple((c, None, None, None, None, None, None) for c in cols)

    def _pragma(self, m):
        name = m.group(2).lower()
        arg = (m.group(3) or "").strip('"')
        if name == "table_info" and arg:
            with self._c._raw.cursor() as c:
                c.execute(
                    "SELECT a.attnum - 1, a.attname, format_type(a.atttypid, a.atttypmod),"
                    " CASE WHEN a.attnotnull THEN 1 ELSE 0 END, NULL,"
                    " COALESCE((SELECT array_position(i.indkey::int2[], a.attnum) FROM pg_index i"
                    "  WHERE i.indrelid=a.attrelid AND i.indisprimary), 0)"
                    " FROM pg_attribute a JOIN pg_class t ON t.oid=a.attrelid"
                    " JOIN pg_namespace n ON n.oid=t.relnamespace"
                    " WHERE t.relname=%s AND n.nspname='public' AND a.attnum>0 AND NOT a.attisdropped"
                    " ORDER BY a.attnum", (arg,))
                rows = [tuple(r) for r in c.fetchall()]
            self._canned(["cid", "name", "type", "notnull", "dflt_value", "pk"], rows)
        elif name == "journal_mode":
            self._canned(["journal_mode"], [("wal",)])
        elif name == "quick_check":
            self._canned(["quick_check"], [("ok",)])
        else:
            self._canned(["result"], [])

    def execute(self, sql, params=None):
        sql_s = sql.strip()
        up = sql_s.upper()
        if up.startswith("PRAGMA"):
            m = _PRAGMA_RE.match(sql_s)
            self._pragma(m) if m else self._canned(["result"], [])
            return self
        if up.startswith("VACUUM") or up.startswith("BEGIN"):
            self._canned(["result"], [])
            return self
        has_params = bool(params)
        if isinstance(params, dict):
            raise OperationalError("Parametry nazwane nie są obsługiwane w trybie PostgreSQL")
        s, info = translate(sql, has_params, self._c)
        pg_params = _sanitize_params(list(params)) if has_params else None
        self._run(s, pg_params, info)
        return self

    def _run(self, s, pg_params, info):
        c = self._c
        raw = c._raw
        cur = raw.cursor(row_factory=_row_factory)
        head = s.lstrip()[:6].upper()
        is_read = head == "SELECT" or head == "WITH  " or head.startswith("WITH")
        sp = USE_SAVEPOINTS and (not is_read or (SP_ALL and c._dirty))
        try:
            if sp:
                raw.execute("SAVEPOINT ru_sp")
            try:
                cur.execute(s, pg_params)
                if info.get("returning"):
                    r = cur.fetchone()
                    self.lastrowid = r[0] if r else None
                    self.rowcount = cur.rowcount if r else 0
                    self._rows = []
                    self._pos = 0
                    self._cur = None
                    self.description = None
                    cur.close()
                    if sp:
                        raw.execute("RELEASE SAVEPOINT ru_sp")
                    c._dirty = True
                    return
            except Exception as _e:
                if is_read and not sp and not c._dirty:
                    raw.rollback()
                if os.environ.get("RU_DB_DEBUG"):
                    print("[DB-DEBUG] błąd SQL:\n", s, "\nparams:", str(pg_params)[:200],
                          "\nERR:", str(_e).split("\n")[0][:200], flush=True)
                if sp:
                    raw.execute("ROLLBACK TO SAVEPOINT ru_sp")
                    raw.execute("RELEASE SAVEPOINT ru_sp")
                raise
            if sp:
                raw.execute("RELEASE SAVEPOINT ru_sp")
            if not is_read:
                c._dirty = True
        except Exception as e:
            import psycopg
            if isinstance(e, psycopg.Error):
                raise _map_error(e) from e
            raise
        self._cur = cur
        self._rows = None
        self.rowcount = cur.rowcount
        self.description = cur.description
        # DDL zmienia katalog (nowe tabele/identity) — odśwież cache metadanych
        if s.lstrip()[:6].upper() in ("CREATE", "ALTER ", "DROP T"):
            invalidate_meta()

    def executemany(self, sql, seq):
        seq = list(seq)
        if not seq:
            self._canned(["result"], [])
            return self
        s, info = translate(sql, True, self._c)
        info.pop("returning", None)
        s = re.sub(r"\s+RETURNING\s+id\s*;?\s*$", "", s, flags=re.I)
        raw = self._c._raw
        cur = raw.cursor()
        try:
            if USE_SAVEPOINTS:
                raw.execute("SAVEPOINT ru_sp")
            try:
                cur.executemany(s, [_sanitize_params(list(p)) for p in seq])
                if USE_SAVEPOINTS:
                    raw.execute("RELEASE SAVEPOINT ru_sp")
            except Exception:
                if USE_SAVEPOINTS:
                    raw.execute("ROLLBACK TO SAVEPOINT ru_sp")
                    raw.execute("RELEASE SAVEPOINT ru_sp")
                raise
        except Exception as e:
            import psycopg
            if isinstance(e, psycopg.Error):
                raise _map_error(e) from e
            raise
        self._c._dirty = True
        self.rowcount = cur.rowcount
        self._canned(["result"], [])
        self.rowcount = cur.rowcount
        return self

    def executescript(self, script):
        for st in split_statements(script):
            self.execute(st)
        return self

    # -- odczyt --
    def _ensure(self):
        if self._rows is None and self._cur is not None:
            try:
                self._rows = self._cur.fetchall() if self._cur.description else []
            except Exception as e:
                import psycopg
                if isinstance(e, psycopg.Error):
                    raise _map_error(e) from e
                raise
            self._pos = 0
            self._cur.close()
            self._cur = None
        if self._rows is None:
            self._rows = []

    def fetchone(self):
        self._ensure()
        if self._pos < len(self._rows):
            r = self._rows[self._pos]
            self._pos += 1
            return r
        return None

    def fetchall(self):
        self._ensure()
        r = self._rows[self._pos:]
        self._pos = len(self._rows)
        return r

    def fetchmany(self, size=None):
        self._ensure()
        size = size or self.arraysize
        r = self._rows[self._pos:self._pos + size]
        self._pos += len(r)
        return r

    def __iter__(self):
        self._ensure()
        while self._pos < len(self._rows):
            r = self._rows[self._pos]
            self._pos += 1
            yield r

    def close(self):
        if self._cur is not None:
            try:
                self._cur.close()
            except Exception:
                pass
            self._cur = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class PGConnection:
    def __init__(self, pool):
        self._pool = pool
        self._raw = pool.getconn()
        self._dirty = False
        self.row_factory = Row
        self.text_factory = str
        self.isolation_level = ""

    def cursor(self):
        return PGCursor(self)

    def execute(self, sql, params=None):
        return PGCursor(self).execute(sql, params)

    def executemany(self, sql, seq):
        return PGCursor(self).executemany(sql, seq)

    def executescript(self, script):
        return PGCursor(self).executescript(script)

    def raw_execute(self, sql):
        """DDL specyficzne dla PG (funkcje/wyzwalacze) — bez tłumaczenia dialektu."""
        try:
            self._raw.execute(sql)
        except Exception as e:
            import psycopg
            if isinstance(e, psycopg.Error):
                raise _map_error(e) from e
            raise
        invalidate_meta()

    def commit(self):
        if self._raw is not None:
            try:
                self._raw.commit()
                self._dirty = False
            except Exception as e:
                import psycopg
                if isinstance(e, psycopg.Error):
                    raise _map_error(e) from e
                raise

    def rollback(self):
        if self._raw is not None:
            self._raw.rollback()
            self._dirty = False

    @property
    def in_transaction(self):
        import psycopg
        return self._raw is not None and \
            self._raw.info.transaction_status != psycopg.pq.TransactionStatus.IDLE

    def close(self):
        raw, self._raw = self._raw, None
        if raw is not None:
            try:
                raw.rollback()
            except Exception:
                pass
            try:
                self._pool.putconn(raw)
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, et, ev, tb):
        if et is None:
            self.commit()
        else:
            self.rollback()
        return False

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def _register_adapters():
    import psycopg
    from decimal import Decimal
    from psycopg.adapt import Dumper, Loader
    from psycopg.pq import Format

    class _TextUnknown(Dumper):
        format = Format.TEXT
        oid = 0

        def dump(self, obj):
            return str(obj).encode()

    class _BoolDumper(Dumper):
        format = Format.TEXT
        oid = 0

        def dump(self, obj):
            return b"1" if obj else b"0"

    class _NumericLoader(Loader):
        format = Format.TEXT

        def load(self, data):
            d = Decimal(bytes(data).decode())
            if d == d.to_integral_value() and "." not in bytes(data).decode():
                return int(d)
            f = float(d)
            return int(f) if f.is_integer() and "." not in bytes(data).decode() else f

    a = psycopg.adapters
    a.register_dumper(int, _TextUnknown)
    a.register_dumper(float, _TextUnknown)
    a.register_dumper(bool, _BoolDumper)
    a.register_loader("numeric", _NumericLoader)


def _pg_init_conn(conn):
    """Strefa czasowa sesji = czas lokalny aplikacji (znaczniki w logu synchronizacji)."""
    tz = os.environ.get("RU_PG_TZ", "Europe/Warsaw")
    conn.execute("SET TIME ZONE %s" % ("'" + tz.replace("'", "") + "'"))
    conn.commit()


def _pg_pool():
    global _pool
    if _pool is None:
        from psycopg_pool import ConnectionPool
        if not DATABASE_URL:
            raise RuntimeError("Brak DATABASE_URL (RU_DATABASE_URL) dla silnika PostgreSQL")
        _register_adapters()
        _pool = ConnectionPool(DATABASE_URL, min_size=1, max_size=POOL_MAX, open=True,
                               kwargs={"autocommit": False}, timeout=30,
                               configure=_pg_init_conn,
                               check=ConnectionPool.check_connection)
        _bootstrap()
    return _pool


def _bootstrap():
    """Jednorazowo: kolacja nocase (porównania bez wielkości liter jak COLLATE NOCASE w SQLite)."""
    with _pool.connection() as c:
        try:
            if not c.execute("SELECT 1 FROM pg_collation WHERE collname='nocase'").fetchone():
                c.execute("CREATE COLLATION nocase (provider = icu, locale = 'und-u-ks-level2',"
                          " deterministic = false)")
        except Exception as e:
            print("[DB] Nie utworzono kolacji nocase:", e)
            c.rollback()
        c.commit()


def _pg_connect():
    return PGConnection(_pg_pool())


def close_pool():
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None
    invalidate_meta()
