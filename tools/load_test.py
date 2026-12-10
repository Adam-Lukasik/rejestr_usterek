"""
Test obciążeniowy: N równoległych klientów HTTP (zapisy + odczyty) na prawdziwym serwerze waitress.

  RU_DB_ENGINE=sqlite   RU_DATA_DIR=<katalog z kopią db> python tools/load_test.py --clients 20 --iters 15
  RU_DB_ENGINE=postgres RU_DATABASE_URL=postgresql://... RU_DATA_DIR=<katalog> python tools/load_test.py ...

Raportuje liczbę błędów (HTTP>=500, wyjątki, 'database is locked') i opóźnienia p50/p95/max.
"""
import argparse
import json
import os
import sys
import threading
import time
import urllib.request
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--clients", type=int, default=20)
    ap.add_argument("--iters", type=int, default=15)
    ap.add_argument("--port", type=int, default=5977)
    a = ap.parse_args()

    import app
    from waitress import serve
    app.init_db()
    conn = app.get_db_connection()
    admin = conn.execute("SELECT id FROM users WHERE role='admin' ORDER BY username LIMIT 1").fetchone()[0]
    conn.execute("INSERT OR REPLACE INTO auth_tokens (token, user_id, created_at, expires_at) VALUES (?,?,?,?)",
                 ("loadtoken", admin, "2026-01-01T00:00:00", "2099-01-01T00:00:00"))
    conn.commit()
    conn.close()

    threading.Thread(target=lambda: serve(app.app, host="127.0.0.1", port=a.port, threads=16, _quiet=True),
                     daemon=True).start()
    time.sleep(1.5)
    base = "http://127.0.0.1:%d" % a.port
    hdr = {"Authorization": "Bearer loadtoken", "Content-Type": "application/json", "X-App-Lang": "pl"}
    lat, errs = [], []
    lock = threading.Lock()

    def call(method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + path, data=data, headers=hdr, method=method)
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                out = r.read()
                code = r.status
        except urllib.error.HTTPError as e:
            out, code = e.read(), e.code
        except Exception as e:
            with lock:
                errs.append("%s %s: %s" % (method, path, e))
            return None, 0
        dt = time.perf_counter() - t0
        with lock:
            lat.append(dt)
            if code >= 500:
                errs.append("%s %s -> %s %s" % (method, path, code, out[:160]))
        try:
            return json.loads(out), code
        except Exception:
            return None, code

    def worker(wid):
        for it in range(a.iters):
            rid = str(uuid.uuid4())
            call("POST", "/api/records", {
                "id": rid, "klient": "K%d" % wid, "model": "M", "projekt": "PS011871", "typ": "Elektryka",
                "element": "-F%d" % it, "opisProblem": "Obciążenie %d/%d" % (wid, it), "created_by": "load"})
            call("POST", "/api/records/%s/solutions" % rid, {"tytul": "W%d" % it, "opis": "x", "created_by": "load"})
            call("GET", "/api/records")
            call("GET", "/api/records/%s/solutions" % rid)
            call("POST", "/api/unit-lists/PS011871-9%02d/entries" % wid,
                 {"opisProblem": "Lista %d/%d" % (wid, it), "klient": "K", "model": "M", "projekt": "PS011871",
                  "typ": "Elektryka", "created_by": "load"})
            call("GET", "/api/unit-lists/PS011871-9%02d" % wid)
            call("PATCH", "/api/records/%s/status" % rid, {"status": "fixed", "fixed_by": "load"})
            call("GET", "/api/zuken/circuit-path?ps=PS011871&q=-F12")

    t0 = time.perf_counter()
    ths = [threading.Thread(target=worker, args=(i,)) for i in range(a.clients)]
    [t.start() for t in ths]
    [t.join() for t in ths]
    wall = time.perf_counter() - t0
    lat.sort()
    n = len(lat)
    print("silnik=%s klienci=%d iteracje=%d żądań=%d czas=%.1fs (%.1f req/s)" % (
        os.environ.get("RU_DB_ENGINE", "sqlite"), a.clients, a.iters, n, wall, n / wall))
    if n:
        print("opóźnienia: p50=%.3fs p95=%.3fs max=%.3fs" % (lat[n // 2], lat[int(n * 0.95)], lat[-1]))
    print("błędy: %d" % len(errs))
    for e in errs[:8]:
        print("  ", e[:220])
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
