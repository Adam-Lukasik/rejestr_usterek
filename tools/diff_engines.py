"""
Test różnicowy SQLite vs PostgreSQL: te same żądania HTTP (Flask test client) na dwóch kopiach tej samej bazy.

  python tools/diff_engines.py --pg postgresql://postgres@127.0.0.1:5433/rejestr_test [--src pgdev/copy.db]

Baza PG musi być wcześniej wypełniona (tools/migrate_sqlite_to_pg.py). Wynik: raport różnic
(status HTTP, JSON). Różnice samej kolejności listy są raportowane osobno jako ORDER.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VOLATILE = {"generated_at", "elapsed", "elapsed_ms", "duration", "now", "time", "timestamp",
            "server_time", "ts", "started_at", "uptime", "last_seen", "first_seen"}


def build_requests(src_db):
    c = sqlite3.connect("file:%s?mode=ro" % src_db.replace("\\", "/"), uri=True)
    c.text_factory = lambda b: b.decode("utf-8", "replace")

    def col(sql, n=3):
        try:
            return [r[0] for r in c.execute(sql).fetchall()][:n]
        except sqlite3.Error:
            return []

    reqs = []

    def G(url):
        reqs.append(("GET", url, None))

    def P(url, body):
        reqs.append(("POST", url, body))

    for u in ["/api/version", "/api/auth/me", "/api/users/list", "/api/users", "/api/lists",
              "/api/records", "/api/unit-lists", "/api/unit-report", "/api/zuken/projects",
              "/api/zuken/kb/status-all", "/api/zuken/reworks", "/api/zuken/pdf/schematics",
              "/api/zuken/glossary", "/api/zuken/bom/catalog", "/api/zuken/bom/suppliers",
              "/api/zuken/bom/categories", "/api/zuken/ps-projects",
              "/api/zuken/summaries/connectors", "/api/zuken/summaries/connector-types",
              "/api/zuken/conn-pinouts", "/api/zuken/summaries/fuses", "/api/zuken/summaries/relays",
              "/api/zuken/aliases", "/api/zuken/terms", "/api/zuken/terms/unknown",
              "/api/zuken/known-devices", "/api/zuken/audit/issues", "/api/zuken/post_update",
              "/api/zuken/audit/scan/status", "/api/zuken/audit/badge", "/api/zuken/audit/ps-meta",
              "/api/zuken/audit/platform-terms", "/api/zuken/audit/patches", "/api/zuken/audit/meta",
              "/api/backup/status", "/api/backup/list", "/api/user-settings",
              "/api/zuken/bom/images/batch-count", "/api/zuken/bom/images/search?q=relay"]:
        G(u)
    G("/api/records?search=bezpiecznik")
    G("/api/zuken/bom/catalog?limit=20&offset=20&q=relay")
    G("/api/zuken/bom/catalog?has_image=1&limit=10")
    G("/api/zuken/terms?q=a&limit=20")
    G("/api/zuken/terms?missing=1&limit=20")

    ps_codes = col("SELECT ps_code FROM zuken_ps_summaries ORDER BY ps_code", 10)
    for ps in ps_codes:
        for u in ["/api/unit-lists?ps=%s", "/api/zuken/audit/badge?ps=%s", "/api/zuken/audit/patches?ps=%s",
                  "/api/zuken/audit/ps-meta?ps=%s", "/api/zuken/audit/issues?ps=%s",
                  "/api/zuken/reworks?ps=%s", "/api/zuken/known-devices?ps=%s",
                  "/api/zuken/summaries/connectors?ps=%s&limit=30", "/api/zuken/summaries/connector-types?ps=%s",
                  "/api/zuken/summaries/fuses?ps=%s&limit=30", "/api/zuken/summaries/relays?ps=%s&limit=30",
                  "/api/zuken/bom/catalog?ps_code=%s&limit=30", "/api/zuken/kb/%s/files",
                  "/api/zuken/kb/%s/controller", "/api/zuken/assist-list?ps=%s"]:
            G(u % ps)
        for typ in ("connectors", "fuses", "relays"):
            G("/api/zuken/summaries/export?ps=%s&type=%s" % (ps, typ))

    rec_ids = col("SELECT id FROM records ORDER BY created", 40)
    for rid in rec_ids:
        G("/api/records/%s/solutions" % rid)
        G("/api/records/%s/photos" % rid)
        G("/api/records/%s/documents" % rid)
    for sid in col("SELECT id FROM solutions ORDER BY id", 15):
        G("/api/solutions/%s/photos" % sid)
        G("/api/solutions/%s/documents" % sid)
    for p in col("SELECT id FROM photos ORDER BY id", 5):
        G("/api/photos/%s" % p)
    for p in col("SELECT id FROM solution_photos ORDER BY id", 5):
        G("/api/solution-photos/%s" % p)
    for uc in col("SELECT DISTINCT unit_code FROM defect_units ORDER BY unit_code", 15):
        G("/api/unit-lists/%s" % uc)
        G("/api/unit-lists/%s/export" % uc)
    for iid in col("SELECT id FROM zuken_issues ORDER BY id", 12):
        G("/api/zuken/audit/issues/%d" % iid)
        G("/api/zuken/audit/issues/%d/files" % iid)
    for rid in col("SELECT id FROM zuken_reworks ORDER BY id", 5):
        G("/api/zuken/reworks/%d/photos" % rid)

    # asystent: wyszukiwanie sygnałów/obwodów/diagnoza
    qs = ["bezpiecznik", "-F12", "K1", "zasilanie", "światła", "battery", "main", "relay", "GND", "klakson"]
    devs = col("SELECT DISTINCT from_device FROM zuken_connections WHERE from_device<>'' ORDER BY from_device", 12)
    for ps in ps_codes[:3]:
        for q in qs + devs:
            for ep in ("signal-path", "circuit-path", "assist-list"):
                G("/api/zuken/%s?ps=%s&q=%s" % (ep, ps, q.replace(" ", "%20").replace("#", "%23")))
    for rid in rec_ids[:20]:
        row = c.execute("SELECT opisProblem, projekt, klient, element, typ FROM records WHERE id=?", (rid,)).fetchone()
        if row:
            P("/api/ai/diagnose", {"opisProblem": row[0], "projekt": row[1], "klient": row[2],
                                    "element": row[3], "typ": row[4], "record_id": rid})
    for t in ("nie działa pompa", "brak zasilania panelu", "bezpiecznik F12 przepalony", "alarm"):
        for ps in ps_codes[:2]:
            P("/api/ai/diagnose", {"opisProblem": t, "projekt": ps, "ps_code": ps})
    return reqs


_WORK_RE = re.compile(r"[A-Za-z]:[\\/][^\"]*?pgdev[\\/]diff[\\/](?:sqlite|pg)")


def _normalize(o):
    if isinstance(o, dict):
        return {k: _normalize(v) for k, v in o.items() if k not in VOLATILE}
    if isinstance(o, list):
        return [_normalize(v) for v in o]
    if isinstance(o, str) and "pgdev" in o:
        return _WORK_RE.sub("WORK", o)
    return o


def _deep_sorted(o):
    if isinstance(o, dict):
        return {k: _deep_sorted(v) for k, v in o.items()}
    if isinstance(o, str) and "\n" in o:
        return sorted(o.splitlines())
    if isinstance(o, list):
        return sorted((_deep_sorted(v) for v in o), key=lambda v: json.dumps(v, sort_keys=True, ensure_ascii=False, default=str))
    return o



_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?")


def _scrub(o, ids):
    if isinstance(o, dict):
        return {k: _scrub(v, ids) for k, v in o.items()}
    if isinstance(o, list):
        return [_scrub(v, ids) for v in o]
    if isinstance(o, str):
        o = _TS_RE.sub("<ts>", o)
        def sub(m):
            return ids.setdefault(m.group(0), "<uuid%d>" % (len(ids) + 1))
        return _UUID_RE.sub(sub, o)
    return o


def run_scenario(cl, hdr, app, out):
    """Sekwencja zapisów (CRUD) — te same kroki na obu silnikach, porównywane po scrubbingu uuid/czasów."""
    import base64
    ids = {}
    ctx = {}

    def step(name, method, url, body=None, capture=None, raw=False):
        url = url.format(**ctx)
        try:
            if body is not None:
                r = cl.open(url, method=method, json=body, headers=hdr)
            else:
                r = cl.open(url, method=method, headers=hdr)
            ct = r.headers.get("Content-Type", "")
            if "json" in ct:
                data = r.get_json()
            elif ct.startswith("text/") or "csv" in ct:
                data = r.get_data(as_text=True)
            else:
                data = "bin:%d" % len(r.get_data())
            if capture and isinstance(data, dict) and capture in data:
                ctx[capture] = data[capture]
            out.append(["SCEN", name, r.status_code, _scrub(data, ids)])
            return data
        except Exception as e:
            out.append(["SCEN", name, "EXC", "%s: %s" % (type(e).__name__, e)])

    png = base64.b64encode(base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")).decode()
    ctx["rid"] = "11111111-2222-3333-4444-555555555555"
    step("rec.create", "POST", "/api/records", {
        "id": ctx["rid"], "created": "2026-12-01T10:00:00", "klient": "KlientX", "model": "M1",
        "projekt": "PS011871", "vin": "VIN1", "typ": "Elektryka", "element": "-F12",
        "opisProblem": "Przepalony bezpiecznik F12 po zalaniu", "opisNaprawa": "", "created_by": "tester"})
    step("rec.create.bad", "POST", "/api/records", {"klient": "x"})
    step("rec.update", "PUT", "/api/records/{rid}", {
        "klient": "KlientX", "model": "M2", "projekt": "PS011871", "vin": "VIN1", "typ": "Elektryka",
        "element": "-F12", "opisProblem": "Zmieniony opis usterki", "opisNaprawa": "Wymiana", "status": "open"})
    step("rec.status", "PATCH", "/api/records/{rid}/status", {"status": "fixed", "fixed_by": "tester"})
    step("rec.get", "GET", "/api/records?search=Zmieniony")
    step("sol.add1", "POST", "/api/records/{rid}/solutions", {"tytul": "Wariant A", "opis": "opis A", "created_by": "tester"}, capture="id")
    ctx["sol1"] = ctx.pop("id", "")
    step("sol.add2", "POST", "/api/records/{rid}/solutions", {"tytul": "", "opis": "opis B", "created_by": "tester"}, capture="id")
    ctx["sol2"] = ctx.pop("id", "")
    step("sol.put", "PUT", "/api/solutions/{sol1}", {"tytul": "Wariant A2", "opis": "opis A2"})
    step("sol.list", "GET", "/api/records/{rid}/solutions")
    step("photo.add", "POST", "/api/records/{rid}/photos", {"filename": "a.png", "data": png}, capture="id")
    ctx["ph"] = ctx.pop("id", "")
    step("photo.list", "GET", "/api/records/{rid}/photos")
    step("photo.get", "GET", "/api/photos/{ph}")
    step("sphoto.add", "POST", "/api/solutions/{sol1}/photos", {"filename": "b.png", "data": png}, capture="id")
    ctx["sph"] = ctx.pop("id", "")
    step("sphoto.list", "GET", "/api/solutions/{sol1}/photos")
    step("unit.quickadd", "POST", "/api/unit-lists/PS011871-901/entries",
         {"opisProblem": "Nie działa klakson", "klient": "KlientX", "model": "M1", "projekt": "PS011871",
          "typ": "Elektryka", "element": "H1", "created_by": "tester"}, capture="record_id")
    ctx["urec"] = ctx.pop("record_id", "")
    step("unit.link", "POST", "/api/unit-lists/PS011871-902/link", {"record_id": ctx["rid"], "solution_id": ctx["sol1"], "note": "n1"})
    step("unit.link.dup", "POST", "/api/unit-lists/PS011871-902/link", {"record_id": ctx["rid"], "solution_id": ctx["sol1"]})
    step("unit.link.range", "POST", "/api/unit-lists/PS011871-903/link",
         {"record_id": ctx["rid"], "scope": "range", "range_from": "900", "range_to": "910"})
    step("unit.list", "GET", "/api/unit-lists/PS011871-902")
    step("unit.list.range", "GET", "/api/unit-lists/PS011871-905")
    step("unit.overview", "GET", "/api/unit-lists?ps=PS011871")
    conn = app.get_db_connection()
    ent = conn.execute("SELECT id FROM defect_units WHERE unit_code=? ORDER BY id", ("PS011871-902",)).fetchall()
    conn.close()
    ctx["eid"] = ent[0][0] if ent else 0
    step("unit.patch", "PATCH", "/api/unit-entries/{eid}", {"note": "nowa", "repaired_at": "2026-12-02"})
    step("unit.export", "GET", "/api/unit-lists/PS011871-902/export")
    step("unit.report", "GET", "/api/unit-report")
    step("unit.del", "DELETE", "/api/unit-entries/{eid}")
    step("lists.put", "PUT", "/api/lists", {"klienci": ["A", "B"], "projekty": ["PS011871"]})
    step("lists.get", "GET", "/api/lists")
    step("rework.create", "POST", "/api/zuken/reworks",
         {"ps_code": "PS011871", "title": "Rework testowy", "description": "opis", "connector": "X1",
          "pin_changes": [{"pin": "1", "from": "A", "to": "B"}]}, capture="id")
    ctx["rw"] = ctx.pop("id", 0)
    step("rework.list", "GET", "/api/zuken/reworks?ps=PS011871")
    step("rework.put", "PUT", "/api/zuken/reworks/{rw}", {"title": "Rework zmieniony", "status": "done"})
    step("rework.del", "DELETE", "/api/zuken/reworks/{rw}")
    step("user.create", "POST", "/api/users", {"username": "diffuser", "full_name": "Diff User", "role": "technik",
                                               "password": "haslo1234", "email": "d@x.pl"})
    step("user.dup", "POST", "/api/users", {"username": "diffuser", "full_name": "Diff User", "role": "technik",
                                            "password": "haslo1234"})
    step("users.list", "GET", "/api/users")
    step("sphoto.del", "DELETE", "/api/solution-photos/{sph}")
    step("photo.del", "DELETE", "/api/photos/{ph}")
    step("sol.del", "DELETE", "/api/solutions/{sol2}")
    step("rec.del", "DELETE", "/api/records/{rid}")
    step("rec.get.after", "GET", "/api/records?search=Zmieniony")
    conn = app.get_db_connection()
    for t, sql in (("tomb", "SELECT table_name, deleted_at IS NOT NULL FROM sync_tombstones ORDER BY table_name, row_id"),
                   ("du", "SELECT unit_code, scope, range_from, range_to, note, repaired_units FROM defect_units ORDER BY unit_code, id"),
                   ("rec", "SELECT klient, model, status, opisProblem, fixed_by FROM records ORDER BY id")):
        rows = [list(r) for r in conn.execute(sql).fetchall()]
        out.append(["SCEN", "db." + t, 200, _scrub(rows, ids)])
    conn.close()


def run_child(engine, data_dir, reqs_file, out_file):
    os.environ["RU_DB_ENGINE"] = engine
    os.environ["RU_DATA_DIR"] = data_dir
    sys.path.insert(0, ROOT)
    import app
    import sync_service
    sync_service.install()
    reqs = json.load(open(reqs_file, encoding="utf-8"))
    conn = app.get_db_connection()
    admin = conn.execute("SELECT id FROM users WHERE role='admin' ORDER BY username LIMIT 1").fetchone()
    conn.execute("INSERT OR REPLACE INTO auth_tokens (token, user_id, created_at, expires_at) VALUES (?,?,?,?)",
                 ("difftoken", admin[0], "2026-01-01T00:00:00", "2099-01-01T00:00:00"))
    conn.commit()
    conn.close()
    cl = app.app.test_client()
    hdr = {"Authorization": "Bearer difftoken", "X-App-Lang": "pl"}
    out = []
    for method, url, body in reqs:
        _t0 = time.perf_counter()
        try:
            r = cl.open(url, method=method, json=body, headers=hdr) if body is not None \
                else cl.open(url, method=method, headers=hdr)
            ct = r.headers.get("Content-Type", "")
            if "json" in ct:
                try:
                    data = _normalize(r.get_json())
                except Exception:
                    data = r.get_data(as_text=True)[:500]
            elif ct.startswith("text/") or "csv" in ct:
                data = r.get_data(as_text=True)
            else:
                data = "bin:" + hashlib.md5(r.get_data()).hexdigest()
            out.append([method, url, r.status_code, data, round(time.perf_counter() - _t0, 4)])
        except Exception as e:
            out.append([method, url, "EXC", "%s: %s" % (type(e).__name__, e), round(time.perf_counter() - _t0, 4)])
    if os.environ.get('RU_DIFF_SCENARIO','1')=='1':
        run_scenario(cl, hdr, app, out)
    json.dump(out, open(out_file, "w", encoding="utf-8"), ensure_ascii=False, default=str)


def _canon(x):
    return json.dumps(x, sort_keys=True, ensure_ascii=False, default=str)


def _first_diff(a, b, path=""):
    if type(a) != type(b):
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and a == b:
            return None
        return "%s: typ %s vs %s (%r vs %r)" % (path, type(a).__name__, type(b).__name__, str(a)[:80], str(b)[:80])
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                return "%s: klucz %s tylko w %s" % (path, k, "PG" if k in b else "SQLite")
            d = _first_diff(a[k], b[k], path + "/" + str(k))
            if d:
                return d
        return None
    if isinstance(a, list):
        if len(a) != len(b):
            return "%s: len %d vs %d" % (path, len(a), len(b))
        for i, (x, y) in enumerate(zip(a, b)):
            d = _first_diff(x, y, "%s[%d]" % (path, i))
            if d:
                return d
        return None
    if a != b:
        if isinstance(a, float) and isinstance(b, float) and abs(a - b) < 1e-6:
            return None
        return "%s: %r vs %r" % (path, str(a)[:100], str(b)[:100])
    return None


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--pg", help="URL bazy PG (zmigrowana)")
    ap.add_argument("--src", default=os.path.join(ROOT, "pgdev", "copy.db"))
    ap.add_argument("--child", nargs=4, metavar=("ENGINE", "DATA_DIR", "REQS", "OUT"))
    ap.add_argument("--max", type=int, default=40, help="ile różnic wypisać")
    ap.add_argument("--no-reload", action="store_true", help="nie przeładowuj PG z --src przed testem")
    a = ap.parse_args()
    if a.child:
        run_child(*a.child)
        return
    work = os.path.join(ROOT, "pgdev", "diff")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(os.path.join(work, "sqlite"))
    os.makedirs(os.path.join(work, "pg"))
    for d in ("sqlite", "pg"):
        shutil.copy(os.path.join(ROOT, "config.json"), os.path.join(work, d, "config.json"))
    shutil.copy(a.src, os.path.join(work, "sqlite", "rejestr_usterek.db"))
    if not a.no_reload:
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        p = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "migrate_sqlite_to_pg.py"),
                            "--src", a.src, "--dst", a.pg, "--reset"],
                           env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if p.returncode or "UWAGA" in p.stdout.replace("zuken_pdf_sheets", ""):
            print(p.stdout[-1500:], p.stderr[-1500:])
        print("PG przeładowany z", a.src)
    reqs = build_requests(a.src)
    rf = os.path.join(work, "reqs.json")
    json.dump(reqs, open(rf, "w", encoding="utf-8"), ensure_ascii=False)
    print("żądań:", len(reqs))
    for eng, dd in (("sqlite", "sqlite"), ("postgres", "pg")):
        env = dict(os.environ)
        if eng == "postgres":
            env["RU_DATABASE_URL"] = a.pg
        env["RU_DB_ENGINE"] = eng
        env["PYTHONHASHSEED"] = "0"
        env["PYTHONIOENCODING"] = "utf-8"
        if eng == "postgres":
            env["RU_DB_DEBUG"] = "1"
        out = os.path.join(work, dd + ".json")
        p = subprocess.run([sys.executable, __file__, "--child", eng, os.path.join(work, dd), rf, out],
                           env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        open(os.path.join(work, dd + ".log"), "w", encoding="utf-8").write(p.stdout + "\n" + p.stderr)
        if p.returncode:
            print(p.stdout[-2000:], p.stderr[-3000:])
            sys.exit("child %s failed" % eng)
    s = json.load(open(os.path.join(work, "sqlite.json"), encoding="utf-8"))
    g = json.load(open(os.path.join(work, "pg.json"), encoding="utf-8"))
    same = order = diff = exc = 0
    shown = 0
    for x, y in zip(s, g):
        if x[2] == "EXC" or y[2] == "EXC":
            if x[2] == y[2] and x[3] == y[3]:
                same += 1
                continue
            exc += 1
            if shown < a.max:
                shown += 1
                print("EXC  %s %s\n     sqlite=%s %s\n     pg    =%s %s" % (x[0], x[1], x[2], str(x[3])[:150], y[2], str(y[3])[:300]))
            continue
        if x[2] == y[2] and _canon(x[3]) == _canon(y[3]):
            same += 1
            continue
        d = _first_diff(x[3], y[3]) if x[2] == y[2] else "status %s vs %s" % (x[2], y[2])
        if x[2] == y[2] and d is None:
            same += 1
            continue
        if x[2] == y[2] and _canon(_deep_sorted(x[3])) == _canon(_deep_sorted(y[3])):
            order += 1
            if shown < a.max:
                shown += 1
                print("ORDER %s %s" % (x[0], x[1]))
            continue
        diff += 1
        if shown < a.max:
            shown += 1
            print("DIFF %s %s\n     %s" % (x[0], x[1], d))
    print("\nrazem %d: zgodne %d, tylko kolejność %d, różne %d, wyjątki %d" % (len(s), same, order, diff, exc))
    ts = sum(x[4] for x in s if len(x) > 4)
    tg = sum(y[4] for y in g if len(y) > 4)
    print("\nCzas żądań (bez scenariusza): SQLite %.1fs, PG %.1fs (PG/SQLite = %.2fx)" % (
        sum(x[4] for x in s if len(x) > 4 and x[0] != "SCEN"), sum(y[4] for y in g if len(y) > 4 and y[0] != "SCEN"),
        (tg / ts) if ts else 0))
    slow = sorted(((y[4] / max(x[4], 0.001), x[4], y[4], x[1]) for x, y in zip(s, g)
                   if len(x) > 4 and len(y) > 4 and y[4] > 0.3), reverse=True)[:12]
    for ratio, a1, b1, u in slow:
        print("  wolniej na PG %5.1fx (SQLite %.2fs, PG %.2fs) %s" % (ratio, a1, b1, u[:100]))
    log = open(os.path.join(work, "pg.log"), encoding="utf-8", errors="replace").read()
    errs = {}
    for m in re.finditer(r"\[DB-DEBUG\] błąd SQL:\n(.*?)\nparams:.*?\nERR: ([^\n]*)", log, re.S):
        sql = " ".join(m.group(1).split())
        key = "%s  <== %s" % (sql[:140], m.group(2)[:120])
        errs[key] = errs.get(key, 0) + 1
    print("\nBłędy SQL w PG (także połknięte przez try/except): %d unikalnych" % len(errs))
    for k, v in sorted(errs.items(), key=lambda kv: -kv[1])[:30]:
        print("  %4dx %s" % (v, k))


if __name__ == "__main__":
    main()
