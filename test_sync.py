"""
Test synchronizacji przyrostowej: hub (SQLite albo PostgreSQL, prawdziwy serwer HTTP) + dwa klienty SQLite (A, B).

  python test_sync.py sqlite          # hub SQLite
  python test_sync.py postgres        # hub PostgreSQL (wymaga RU_TEST_PG_URL bazy admin, domyślnie pgdev: port 5433)

Każda instancja to osobny proces CLI (tools/sync_cli.py) z własnym RU_DATA_DIR.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
HUB_PORT = 5983
ok = True
PGBIN = os.path.join(ROOT, "pgdev", "pgsql", "bin")
PG_ADMIN = os.environ.get("RU_TEST_PG_ADMIN", "postgresql://postgres@127.0.0.1:5433/postgres")
PG_DB = "rejestr_sync_hub"


def check(name, cond, info=""):
    global ok
    print(("PASS " if cond else "FAIL ") + name + ((" " + str(info)[:300]) if (info and not cond) else ""))
    ok = ok and bool(cond)


class Inst:
    def __init__(self, name, engine, url=""):
        self.name, self.engine, self.url = name, engine, url
        self.dir = tempfile.mkdtemp(prefix="rusync_" + name + "_")
        shutil.copy(os.path.join(ROOT, "config.json"), os.path.join(self.dir, "config.json"))

    def env(self):
        e = dict(os.environ, RU_DB_ENGINE=self.engine, RU_DATA_DIR=self.dir, PYTHONIOENCODING="utf-8",
                 PYTHONHASHSEED="0")
        if self.url:
            e["RU_DATABASE_URL"] = self.url
        e["RU_NO_AUTOBACKUP"] = "1"
        return e

    def cli(self, *args):
        p = subprocess.run([PY, os.path.join(ROOT, "tools", "sync_cli.py"), *args], env=self.env(),
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        if p.returncode:
            raise RuntimeError("%s %s -> %s\n%s" % (self.name, args, p.returncode, p.stderr[-1500:]))
        lines = [l for l in p.stdout.splitlines() if l.startswith("{")]
        return json.loads(lines[-1]) if lines else {}

    def api(self, method, path, body=None):
        args = ["api", method, path] + ([json.dumps(body, ensure_ascii=False)] if body is not None else [])
        return self.cli(*args)

    def sync(self, hub_url):
        return self.cli("sync", hub_url, "admin", "admin123")

    def state(self):
        return self.cli("state")


def wait_http(url, timeout=60):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            urllib.request.urlopen(url, timeout=2).read()
            return True
        except Exception:
            time.sleep(0.5)
    return False


def main():
    engine = (sys.argv[1] if len(sys.argv) > 1 else "sqlite").lower()
    hub_url_db = ""
    if engine == "postgres":
        import psycopg
        with psycopg.connect(PG_ADMIN, autocommit=True) as c:
            c.execute("DROP DATABASE IF EXISTS %s" % PG_DB)
            c.execute("CREATE DATABASE %s TEMPLATE template0 ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C'" % PG_DB)
        hub_url_db = PG_ADMIN.rsplit("/", 1)[0] + "/" + PG_DB
    hub = Inst("hub", engine, hub_url_db)
    A = Inst("A", "sqlite")
    B = Inst("B", "sqlite")
    for i in (hub, A, B):
        i.cli("init")
    env = hub.env()
    env["RU_PORT"] = str(HUB_PORT)
    env["RU_HOST"] = "127.0.0.1"
    srv = subprocess.Popen([PY, os.path.join(ROOT, "server_main.py")], env=env, cwd=ROOT,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = "http://127.0.0.1:%d" % HUB_PORT
    try:
        check("hub startuje", wait_http(url + "/api/version"))
        png = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
        R1 = "aaaaaaaa-0000-4000-8000-000000000001"
        R2 = "aaaaaaaa-0000-4000-8000-000000000002"

        # --- 1. A tworzy dane
        A.api("POST", "/api/records", {"id": R1, "klient": "KA", "model": "M", "projekt": "PS011871", "typ": "Elektryka",
                                       "element": "-F12", "opisProblem": "Przepalony bezpiecznik", "created_by": "A"})
        s1 = A.api("POST", "/api/records/%s/solutions" % R1, {"tytul": "W1", "opis": "opis", "created_by": "A"})["data"]
        A.api("POST", "/api/records/%s/photos" % R1, {"filename": "a.png", "data": png})
        A.api("POST", "/api/solutions/%s/photos" % s1["id"], {"filename": "b.png", "data": png})
        A.api("POST", "/api/unit-lists/PS011871-901/entries", {"opisProblem": "Klakson", "klient": "KA", "model": "M",
                                                             "projekt": "PS011871", "typ": "Elektryka"})
        A.api("POST", "/api/unit-lists/PS011871-902/link", {"record_id": R1, "scope": "range",
                                                          "range_from": "900", "range_to": "910"})
        A.api("PUT", "/api/lists", {"klienci": ["KA", "KB"]})
        r = A.sync(url)
        check("A push: są zmiany", r["pushed"] > 5, r)
        hs = hub.state()
        check("hub ma rekord R1 i dziecko", any(x["id"] == R1 for x in hs["records"]) and len(hs["photos"]) == 1
              and len(hs["solutions"]) == 1 and len(hs["solution_photos"]) == 1, {k: len(v) for k, v in hs.items()})
        check("hub ma defect_units (2)", len(hs["defect_units"]) == 2, hs["defect_units"])

        # --- 2. B pobiera wszystko
        r = B.sync(url)
        check("B pull: są zmiany", r["pulled"] > 5, r)
        sa, sb = A.state(), B.state()
        sh = hub.state()
        check("B == A (po 1. sync)", sa == sb, [k for k in sa if sa[k] != sb[k]])
        check("hub == A", sa == sh, [k for k in sa if sa[k] != sh[k]])
        r = B.sync(url)
        check("B idempotentny: nic do wysłania", r["pushed"] == 0, r)

        # --- 3. konflikt edycji R1 (A wcześniej, B później -> wygrywa B)
        A.api("PUT", "/api/records/%s" % R1, {"klient": "KA", "model": "M", "projekt": "PS011871", "typ": "Elektryka",
                                              "element": "-F12", "opisProblem": "Edycja A", "status": "open"})
        time.sleep(1.2)
        B.api("PUT", "/api/records/%s" % R1, {"klient": "KA", "model": "M", "projekt": "PS011871", "typ": "Elektryka",
                                              "element": "-F12", "opisProblem": "Edycja B (nowsza)", "status": "open"})
        A.sync(url)          # hub dostaje edycję A
        B.sync(url)          # B nowszy -> wygrywa na hubie, pull nic nie zmienia
        A.sync(url)          # A dostaje wersję B
        for nm, st in (("A", A.state()), ("B", B.state()), ("hub", hub.state())):
            rec = [x for x in st["records"] if x["id"] == R1][0]
            check("konflikt: %s ma 'Edycja B'" % nm, rec["opisProblem"] == "Edycja B (nowsza)", rec["opisProblem"])

        # --- 4. B tworzy R2, wszyscy synchronizują, potem A usuwa R2
        B.api("POST", "/api/records", {"id": R2, "klient": "KB", "model": "M", "projekt": "PS011871", "typ": "Mechanika",
                                       "opisProblem": "Drugi rekord", "created_by": "B"})
        B.api("POST", "/api/records/%s/photos" % R2, {"filename": "c.png", "data": png})
        B.sync(url)
        A.sync(url)
        check("A ma R2 + zdjęcie", any(x["id"] == R2 for x in A.state()["records"]) and len(A.state()["photos"]) == 2)
        A.api("DELETE", "/api/records/%s" % R2)
        A.sync(url)
        B.sync(url)
        for nm, st in (("A", A.state()), ("B", B.state()), ("hub", hub.state())):
            check("usunięcie R2 propaguje (%s)" % nm,
                  not any(x["id"] == R2 for x in st["records"]) and len(st["photos"]) == 1,
                  (len(st["records"]), len(st["photos"])))

        # --- 5. defect_units: seria — naprawy per egzemplarz z dwóch stron scalają się
        def entry(inst, code, scope):
            items = inst.api("GET", "/api/unit-lists/" + code)["data"]["items"]
            return [e["entry_id"] for e in items if e["scope"] == scope][0]

        B.sync(url)
        ea = entry(A, "PS011871-905", "range")
        A.api("PATCH", "/api/unit-entries/%d" % ea, {"unit_repair": {"code": "PS011871-905", "date": "2026-12-01", "by": "A"}})
        time.sleep(1.2)
        eb = entry(B, "PS011871-906", "range")
        B.api("PATCH", "/api/unit-entries/%d" % eb, {"unit_repair": {"code": "PS011871-906", "date": "2026-12-02", "by": "B"}})
        A.sync(url)
        B.sync(url)
        A.sync(url)
        for nm, st in (("A", A.state()), ("B", B.state()), ("hub", hub.state())):
            du = [x for x in st["defect_units"] if x["scope"] == "range"][0]
            ru = json.loads(du["repaired_units"] or "{}")
            check("seria: naprawy 905 i 906 scalone (%s)" % nm, "PS011871-905" in ru and "PS011871-906" in ru, ru)

        # --- 6. usunięcie wpisu listy egzemplarza
        quick = [x for x in A.state()["defect_units"] if x["scope"] == "unit"][0]
        qid = entry(A, "PS011871-901", "unit")
        A.api("DELETE", "/api/unit-entries/%d" % qid)
        A.sync(url)
        B.sync(url)
        for nm, st in (("A", A.state()), ("B", B.state()), ("hub", hub.state())):
            check("usunięty wpis listy zniknął (%s)" % nm, not any(x["uid"] == quick["uid"] for x in st["defect_units"]))

        # --- 7. końcowa zgodność i idempotencja
        for _ in range(2):
            A.sync(url)
            B.sync(url)
        sa, sb, sh = A.state(), B.state(), hub.state()
        check("A == B == hub (koniec)", sa == sb == sh, [k for k in sa if not (sa[k] == sb[k] == sh[k])])
        r = A.sync(url)
        check("A: brak zmian do wysłania", r["pushed"] == 0, r)
        st = A.cli("status")
        check("status: peer w stanie klienta", url in st["peers"], st)
    finally:
        srv.terminate()
        try:
            srv.wait(10)
        except Exception:
            srv.kill()
        for i in (hub, A, B):
            shutil.rmtree(i.dir, ignore_errors=True)
    print("\nALL OK" if ok else "\nSOME FAILURES")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
