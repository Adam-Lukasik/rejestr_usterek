"""
Test Systemu Zgłoszeń (tickety ECR/ECN + uprawnienia).

  python test_tickets.py

Startuje prawdziwy serwer (server_main.py, tryb RU_SERVER=1) na tymczasowym
RU_DATA_DIR z czystą bazą SQLite i przechodzi scenariusze API:
- numeracja per typ+rok, CRUD, workflow statusów, komentarze, obserwatorzy
- macierz uprawnień: zgłaszający/wykonawca/kierownik/admin zgłoszeń/admin rejestru
- rozdzielenie administracji: admin rejestru NIE kasuje ticketów ani działów;
  admin zgłoszeń NIE zarządza kontami rejestru; konta operatorów tylko z rolą operator
- operator_guard: operator nie ma dostępu do API rejestru
"""
import json
import os
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
import sys
import tempfile
import time
import urllib.request
import urllib.error

ROOT = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
PORT = 5991
BASE = "http://127.0.0.1:%d" % PORT
ok = True


def check(name, cond, info=""):
    global ok
    print(("PASS " if cond else "FAIL ") + name + (("  " + str(info)[:400]) if (info and not cond) else ""))
    ok = ok and bool(cond)


def req(method, path, token=None, body=None):
    r = urllib.request.Request(BASE + path, method=method)
    r.add_header("Content-Type", "application/json")
    if token:
        r.add_header("Authorization", "Bearer " + token)
    data = json.dumps(body).encode() if body is not None else None
    try:
        with urllib.request.urlopen(r, data=data, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8"))
        except Exception:
            return e.code, {}


def login(username, password):
    st, d = req("POST", "/api/auth/login", body={"username": username, "password": password})
    return d.get("token") if st == 200 else None


def wait_http(url, timeout=90):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            urllib.request.urlopen(url, timeout=2).read()
            return True
        except Exception:
            time.sleep(0.5)
    return False


def main():
    global ok
    tmp = tempfile.mkdtemp(prefix="rutickets_")
    shutil.copy(os.path.join(ROOT, "config.json"), os.path.join(tmp, "config.json"))
    env = dict(os.environ, RU_DATA_DIR=tmp, RU_HOST="127.0.0.1", RU_PORT=str(PORT),
               PYTHONIOENCODING="utf-8", RU_NO_AUTOBACKUP="1")
    srv = subprocess.Popen([PY, os.path.join(ROOT, "server_main.py")], env=env, cwd=ROOT,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        if not wait_http(BASE + "/api/version"):
            print("FAIL serwer nie wstał")
            sys.exit(1)

        # ── setup kont ────────────────────────────────────────────────
        admin = login("admin", "admin123")
        check("login admina rejestru", bool(admin))

        users = {}
        for uname, role in (("manager_q", "technik"), ("worker1", "technik"),
                            ("worker_op", "operator"), ("tadmin", "operator"),
                            ("outsider", "technik")):
            st, d = req("POST", "/api/users", admin,
                        {"username": uname, "full_name": uname.title(), "role": role, "password": "test1234"})
            check("admin zakłada konto %s (%s)" % (uname, role), st == 201, d)
            users[uname] = d.get("id")

        # bootstrap: admin rejestru nadaje flagę is_ticket_admin kontu tadmin
        st, d = req("PUT", "/api/users/%s" % users["tadmin"], admin,
                    {"username": "tadmin", "full_name": "Tadmin", "role": "operator",
                     "is_active": True, "is_ticket_admin": True})
        check("bootstrap is_ticket_admin przez admina rejestru", st == 200, d)

        tokens = {u: login(u, "test1234") for u in users}
        check("login tadmin", bool(tokens["tadmin"]))
        # operator dostaje pola zgłoszeniowe w /api/auth/me
        st, me = req("GET", "/api/auth/me", tokens["tadmin"])
        check("auth/me zwraca is_ticket_admin", me.get("user", {}).get("is_ticket_admin") is True, me)

        # ── rozdzielenie administracji: działy ────────────────────────
        st, d = req("POST", "/api/departments", admin, {"key": "jakosc", "name": "Jakość"})
        check("admin rejestru NIE może utworzyć działu (403)", st == 403, (st, d))
        st, d = req("POST", "/api/departments", tokens["tadmin"], {"key": "jakosc", "name": "Jakość", "color": "#ff0000"})
        check("admin zgłoszeń tworzy dział jakosc", st == 201, d)
        st, d = req("POST", "/api/departments", tokens["tadmin"], {"key": "rnd", "name": "R&D"})
        check("admin zgłoszeń tworzy dział rnd", st == 201, d)
        st, d = req("POST", "/api/departments", tokens["tadmin"], {"key": "jakosc", "name": "Duplikat"})
        check("duplikat klucza działu (409)", st == 409, d)
        dept_jakosc_id = None
        st, d = req("GET", "/api/departments?all=1", tokens["tadmin"])
        for dep in d.get("departments", []):
            if dep["key"] == "jakosc":
                dept_jakosc_id = dep["id"]
        check("lista działów z webhookiem dla admina (pełne pola)", bool(dept_jakosc_id), d)
        st, d = req("GET", "/api/departments", tokens["worker1"])
        nohook = all("webhook_url" not in dep for dep in d.get("departments", []))
        check("lista działów bez webhook_url dla zwykłego usera", nohook, d)

        # admin zgłoszeń nie zarządza kontami rejestru
        st, d = req("PUT", "/api/users/%s" % users["worker1"], tokens["tadmin"],
                    {"username": "worker1", "full_name": "X", "role": "technik"})
        check("admin zgłoszeń NIE może PUT /api/users (403)", st == 403, d)
        st, d = req("DELETE", "/api/users/%s" % users["worker1"], tokens["tadmin"])
        check("admin zgłoszeń NIE może DELETE /api/users (403)", st == 403, d)

        # pola zgłoszeniowe użytkowników
        st, d = req("PATCH", "/api/tickets/users/%s" % users["manager_q"], tokens["tadmin"],
                    {"department": "jakosc", "is_manager": True})
        check("admin zgłoszeń ustawia kierownika działu", st == 200, d)
        st, d = req("PATCH", "/api/tickets/users/%s" % users["worker1"], tokens["tadmin"],
                    {"department": "jakosc"})
        check("admin zgłoszeń przypisuje worker1 do jakosc", st == 200, d)
        st, d = req("PATCH", "/api/tickets/users/%s" % users["outsider"], tokens["tadmin"],
                    {"department": "rnd"})
        check("admin zgłoszeń przypisuje outsider do rnd", st == 200, d)

        # konta operatorów
        st, d = req("POST", "/api/tickets/operators", tokens["tadmin"],
                    {"username": "op2", "full_name": "Operator Dwa", "password": "test1234"})
        check("admin zgłoszeń zakłada konto operatora", st == 201, d)
        users["op2"] = d.get("id")
        st, d = req("POST", "/api/tickets/operators", tokens["tadmin"],
                    {"username": "op3", "full_name": "X", "password": "test1234", "role": "technik"})
        check("konto operatora z rolą technik odrzucone (403)", st == 403, d)
        st, d = req("POST", "/api/tickets/operators", tokens["worker1"],
                    {"username": "op4", "full_name": "X", "password": "test1234"})
        check("zwykły user NIE zakłada kont operatorów (403)", st == 403, d)

        # prze-logowanie manager_q żeby dostał świeże department/is_manager w tokenie
        tokens["manager_q"] = login("manager_q", "test1234")
        st, me = req("GET", "/api/auth/me", tokens["manager_q"])
        check("manager_q ma department=jakosc i is_manager",
              me.get("user", {}).get("department") == "jakosc" and me.get("user", {}).get("is_manager") is True, me)

        # ── tworzenie ticketów i numeracja ────────────────────────────
        st, d = req("POST", "/api/tickets", tokens["worker1"],
                    {"title": "Zepsuty zacisk w wiązce", "type": "usterka_prod", "department": "jakosc",
                     "description": "Opis problemu", "project_ps": "PS012055"})
        check("worker1 tworzy ticket", st == 201, d)
        tk1 = d.get("ticket", {})
        year = time.strftime("%Y")
        check("numeracja UP-<rok>-0001", tk1.get("number", "").startswith("UP-%s-0001" % year), tk1.get("number"))
        st, d = req("POST", "/api/tickets", tokens["worker1"],
                    {"title": "Zmiana przekroju przewodu", "type": "ecr", "department": "jakosc"})
        tk2 = d.get("ticket", {})
        check("numeracja ECR per typ osobno", tk2.get("number", "").startswith("ECR-%s-0001" % year), tk2.get("number"))
        st, d = req("POST", "/api/tickets", tokens["worker1"],
                    {"title": "Drugi ECR", "type": "ecr", "department": "rnd"})
        check("sekwencja ECR rośnie", d.get("ticket", {}).get("number", "").endswith("-0002"), d.get("ticket", {}).get("number"))
        st, d = req("POST", "/api/tickets", tokens["worker1"],
                    {"title": "Bez działu", "type": "ecr", "department": ""})
        check("brak działu (400)", st == 400, d)
        st, d = req("POST", "/api/tickets", tokens["worker1"],
                    {"title": "Zły typ", "type": "xxx", "department": "jakosc"})
        check("zły typ (400)", st == 400, d)

        t1 = tk1["id"]
        t2 = tk2["id"]

        # ── workflow i uprawnienia ────────────────────────────────────
        st, d = req("PATCH", "/api/tickets/%s/status" % t1, tokens["worker1"], {"status": "in_progress"})
        check("zgłaszający nie będący wykonawcą nie rusza karty (403)", st == 403, d)

        # kierownik przydziela worker1 z terminem i priorytetem
        st, d = req("PATCH", "/api/tickets/%s/assign" % t1, tokens["manager_q"],
                    {"assignee_id": users["worker1"], "due_date": "2099-01-15", "priority": "high"})
        check("kierownik przydziela wykonawcę z terminem", st == 200, d)
        check("priorytet ustawiony", d.get("ticket", {}).get("priority") == "high", d)

        # przydział osoby spoza działu przez kierownika — blokada
        st, d = req("PATCH", "/api/tickets/%s/assign" % t1, tokens["manager_q"],
                    {"assignee_id": users["outsider"]})
        check("kierownik nie przydziela spoza działu (400)", st == 400, d)
        # ticket admin może
        st, d = req("PATCH", "/api/tickets/%s/assign" % t1, tokens["tadmin"],
                    {"assignee_id": users["worker1"]})
        check("admin zgłoszeń przydziela dowolnie", st == 200, d)

        # zły format terminu
        st, d = req("PATCH", "/api/tickets/%s/assign" % t1, tokens["manager_q"], {"due_date": "15.01.2099"})
        check("zły format terminu (400)", st == 400, d)

        # wykonawca: new -> in_progress -> verification
        st, d = req("PATCH", "/api/tickets/%s/status" % t1, tokens["worker1"], {"status": "in_progress"})
        check("wykonawca new->in_progress", st == 200, d)
        st, d = req("PATCH", "/api/tickets/%s/status" % t1, tokens["worker1"], {"status": "closed"})
        check("in_progress->closed niedozwolone (400)", st == 400, d)
        st, d = req("PATCH", "/api/tickets/%s/status" % t1, tokens["worker1"], {"status": "verification"})
        check("wykonawca in_progress->verification", st == 200, d)
        st, d = req("PATCH", "/api/tickets/%s/status" % t1, tokens["worker1"], {"status": "closed"})
        check("wykonawca nie zamyka z weryfikacji (403)", st == 403, d)

        # kierownik cofa bez powodu -> 400, z powodem -> ok + komentarz
        st, d = req("PATCH", "/api/tickets/%s/status" % t1, tokens["manager_q"], {"status": "in_progress"})
        check("cofnięcie bez powodu (400)", st == 400, d)
        st, d = req("PATCH", "/api/tickets/%s/status" % t1, tokens["manager_q"],
                    {"status": "in_progress", "reason": "Brakuje zdjęcia montażu"})
        check("kierownik cofa z powodem", st == 200, d)
        st, d = req("GET", "/api/tickets/%s/comments" % t1, tokens["worker1"])
        check("komentarz-systemowy z powodem w wątku",
              any("Brakuje zdjęcia" in c.get("body", "") for c in d.get("comments", [])), d)

        # wykonawca znów oddaje, kierownik zamyka
        req("PATCH", "/api/tickets/%s/status" % t1, tokens["worker1"], {"status": "verification"})
        st, d = req("PATCH", "/api/tickets/%s/status" % t1, tokens["manager_q"], {"status": "closed"})
        check("kierownik zamyka z weryfikacji", st == 200, d)
        check("closed_by/closed_at ustawione", bool(d.get("ticket", {}).get("closed_at")), d.get("ticket", {}))

        # reopen
        st, d = req("PATCH", "/api/tickets/%s/status" % t1, tokens["manager_q"], {"status": "in_progress"})
        check("kierownik reopen closed->in_progress", st == 200, d)

        # odrzucenie drugiego ticketu + wstrzymanie
        st, d = req("PATCH", "/api/tickets/%s/status" % t2, tokens["manager_q"], {"status": "rejected"})
        check("kierownik odrzuca new->rejected", st == 200, d)
        st, d = req("PATCH", "/api/tickets/%s/status" % t2, tokens["manager_q"], {"status": "new"})
        check("rejected->new (reopen)", st == 200, d)

        # ── komentarze / obserwatorzy / historia ──────────────────────
        st, d = req("POST", "/api/tickets/%s/comments" % t1, tokens["worker1"], {"body": "Pierwszy komentarz"})
        check("dodanie komentarza", st == 201, d)
        cid = d.get("id")
        st, d = req("DELETE", "/api/tickets/comments/%s" % cid, tokens["outsider"])
        check("cudzy komentarz — brak kasowania (403)", st == 403, d)
        st, d = req("DELETE", "/api/tickets/comments/%s" % cid, tokens["worker1"])
        check("autor kasuje komentarz w 15 min", st == 200, d)

        st, d = req("POST", "/api/tickets/%s/watch" % t1, tokens["outsider"])
        check("toggle obserwacji on", st == 200 and d.get("watching") is True, d)
        st, d = req("POST", "/api/tickets/%s/watch" % t1, tokens["outsider"])
        check("toggle obserwacji off", st == 200 and d.get("watching") is False, d)

        st, d = req("GET", "/api/tickets/%s" % t1, tokens["worker1"])
        tk = d.get("ticket", {})
        kinds = [e.get("kind") for e in tk.get("events", [])]
        check("historia zdarzeń kompletna",
              all(k in kinds for k in ("created", "status", "assignee", "due_date", "priority")), kinds)
        check("detal niesie flagi can", "can" in tk and "move_to" in tk.get("can", {}), tk.get("can"))
        check("assignee_name rozwiązany", tk.get("assignee_name") == "Worker1", tk.get("assignee_name"))

        # ── załączniki ────────────────────────────────────────────────
        png = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
        st, d = req("POST", "/api/tickets/%s/photos" % t1, tokens["worker1"],
                    {"filename": "foto.png", "data": png})
        check("upload zdjęcia", st == 201, d)
        pid = d.get("id")
        st, d = req("GET", "/api/ticket-photos/%s" % pid, tokens["outsider"])
        check("podgląd zdjęcia dla zalogowanego", st == 200 and bool(d.get("data")), st)
        st, d = req("POST", "/api/tickets/%s/documents" % t1, tokens["worker1"],
                    {"filename": "spec.pdf", "data": png})
        check("upload dokumentu", st == 201, d)
        did = d.get("id")
        # raw dokumentu — binarny strumień, nie JSON
        r = urllib.request.Request(BASE + "/api/ticket-documents/%s/raw" % did)
        r.add_header("Authorization", "Bearer " + tokens["worker1"])
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                raw_ok = resp.status == 200 and len(resp.read()) > 0
        except Exception:
            raw_ok = False
        check("raw dokumentu", raw_ok)

        # ── lista / filtry ────────────────────────────────────────────
        st, d = req("GET", "/api/tickets?department=jakosc", tokens["worker1"])
        check("filtr działu", all(t["department"] == "jakosc" for t in d.get("tickets", [])) and len(d.get("tickets", [])) >= 2, d)
        st, d = req("GET", "/api/tickets?mine=assignee", tokens["worker1"])
        check("filtr mine=assignee", all(t["assignee_id"] == users["worker1"] for t in d.get("tickets", [])), d)
        st, d = req("GET", "/api/tickets?q=zacisk", tokens["worker1"])
        check("szukajka", any("zacisk" in t["title"].lower() for t in d.get("tickets", [])), d)
        st, d = req("GET", "/api/tickets?due_from=2099-01-01&due_to=2099-12-31", tokens["worker1"])
        check("filtr zakresu terminów", len(d.get("tickets", [])) >= 1, d)
        st, d = req("GET", "/api/tickets?status=new,in_progress&summary=1", tokens["worker1"])
        check("filtr multi-status + summary", st == 200, d)
        st, d = req("GET", "/api/tickets/meta", tokens["worker1"])
        check("meta: typy+priorytety+statusy+działy+badges",
              all(k in d for k in ("types", "priorities", "statuses", "departments", "badges")), d)
        st, d = req("GET", "/api/tickets/projects", tokens["worker1"])
        check("lista projektów PS", st == 200 and "projects" in d, d)

        # ── rozdzielenie administracji: kasowanie ─────────────────────
        st, d = req("DELETE", "/api/tickets/%s" % t2, admin)
        check("admin rejestru NIE kasuje ticketu (403)", st == 403, d)
        st, d = req("DELETE", "/api/tickets/%s" % t2, tokens["manager_q"])
        check("kierownik NIE kasuje ticketu (403)", st == 403, d)
        st, d = req("DELETE", "/api/tickets/%s" % t2, tokens["tadmin"])
        check("admin zgłoszeń kasuje ticket", st == 200, d)
        st, d = req("GET", "/api/tickets/%s" % t2, tokens["worker1"])
        check("skasowany ticket znika (404)", st == 404, d)

        # kasowanie działu w użyciu
        st, d = req("DELETE", "/api/departments/%s" % dept_jakosc_id, tokens["tadmin"])
        check("dział w użyciu nie do skasowania (409)", st == 409, d)

        # ── operator_guard ────────────────────────────────────────────
        st, d = req("GET", "/api/records", tokens["worker_op"])
        check("operator: GET /api/records -> 403", st == 403, d)
        st, d = req("GET", "/api/tickets", tokens["worker_op"])
        check("operator: GET /api/tickets -> 200", st == 200, d)
        st, d = req("GET", "/api/zuken/projects", tokens["worker_op"])
        check("operator: GET /api/zuken/projects -> 403", st == 403, d)
        st, d = req("POST", "/api/tickets", tokens["worker_op"],
                    {"title": "Zgłoszenie operatora", "type": "zadanie", "department": "jakosc"})
        check("operator tworzy ticket", st == 201, d)
        t3 = d.get("ticket", {}).get("id")
        check("numeracja ZAD per typ", d.get("ticket", {}).get("number", "").startswith("ZAD-%s-0001" % year), d.get("ticket", {}).get("number"))
        st, d = req("GET", "/api/users/list", tokens["worker_op"])
        check("operator: users/list dostępna (wybór wykonawców)", st == 200, d)

        # ── powiadomienia Teams (mock webhook) ────────────────────────
        received = []

        class Hook(BaseHTTPRequestHandler):
            def do_POST(self):
                ln = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(ln)
                try:
                    received.append(json.loads(body.decode("utf-8")))
                except Exception:
                    received.append({"raw": body[:100].decode("utf-8", "replace")})
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *a):
                pass

        mock = HTTPServer(("127.0.0.1", 0), Hook)
        mock_port = mock.server_address[1]
        mock_thread = threading.Thread(target=mock.serve_forever, daemon=True)
        mock_thread.start()
        hook_url = "http://127.0.0.1:%d/hook" % mock_port

        def wait_payload(pred, timeout=8.0):
            deadline = time.time() + timeout
            while time.time() < deadline:
                for p in received:
                    if pred(p):
                        return p
                time.sleep(0.15)
            return None

        # webhook adminowi rejestru (jest jednocześnie wykonawcą testowego ticketa)
        st, d = req("GET", "/api/users", admin)
        admin_uid = [u for u in d if u["username"] == "admin"][0]["id"]
        st, d = req("PATCH", "/api/tickets/users/%s" % admin_uid, tokens["tadmin"],
                    {"teams_webhook": hook_url})
        check("ustawienie webhooka użytkownika", st == 200, d)

        # przydzielenie istniejącego ticketa adminowi → payload ticket_assigned
        st, d = req("GET", "/api/tickets?department=jakosc", tokens["tadmin"])
        t_ass = d["tickets"][0]["id"]
        st, d = req("PATCH", "/api/tickets/%s/assign" % t_ass, tokens["tadmin"],
                    {"assignee_id": admin_uid, "priority": "high"})
        check("przydział z webhookiem", st == 200, d)
        p = wait_payload(lambda x: x.get("type") == "ticket_assigned")
        check("webhook: payload ticket_assigned", bool(p), received)
        if p:
            check("payload ma number i płaski format", bool(p.get("number")) and "text" in p, p)

        # webhook działu + notify_new → ticket_new_in_dept przy tworzeniu
        st, d = req("PUT", "/api/departments/%s" % dept_jakosc_id, tokens["tadmin"],
                    {"webhook_url": hook_url, "notify_new": True})
        check("ustawienie webhooka działu", st == 200, d)
        st, d = req("POST", "/api/tickets", tokens["tadmin"],
                    {"title": "Ticket z powiadomieniem działu", "type": "zadanie", "department": "jakosc"})
        check("utworzenie ticketa (dept webhook)", st == 201, d)
        p = wait_payload(lambda x: x.get("type") == "ticket_new_in_dept")
        check("webhook: payload ticket_new_in_dept", bool(p), received)

        # digest zaległości — ręczne wyzwolenie (ticket wymaga terminu w przeszłości)
        st, d = req("PATCH", "/api/tickets/%s/assign" % t_ass, tokens["tadmin"],
                    {"due_date": "2020-01-01"})
        check("ustawienie przeterminowanego terminu", st == 200, d)
        st, d = req("POST", "/api/tickets/digest-now", tokens["tadmin"], {})
        check("digest-now endpoint", st == 200, d)
        p = wait_payload(lambda x: x.get("type") == "tickets_overdue_digest")
        check("webhook: payload overdue digest", bool(p), received)
        if p:
            check("digest ma listę tickets", isinstance(p.get("tickets"), list) and len(p["tickets"]) >= 1, p)

        # test webhooka przez endpoint (user_id)
        st, d = req("POST", "/api/tickets/webhook-test", tokens["tadmin"], {"user_id": admin_uid})
        check("webhook-test endpoint", st == 200 and d.get("ok"), d)
        p = wait_payload(lambda x: x.get("type") == "webhook_test")
        check("webhook: payload testowy", bool(p), received)

        # worker_op nie ma uprawnień do testu webhooka
        st, d = req("POST", "/api/tickets/webhook-test", tokens["worker_op"], {"user_id": admin_uid})
        check("webhook-test bez uprawnień -> 403", st == 403, d)

        # public-url: zapis i odczyt
        st, d = req("PUT", "/api/tickets/public-url", tokens["tadmin"], {"url": "http://serwer.test:5050"})
        check("public-url zapis", st == 200, d)
        st, d = req("GET", "/api/tickets/public-url", tokens["worker1"])
        check("public-url odczyt", st == 200 and d.get("url") == "http://serwer.test:5050", d)

        mock.shutdown()
        mock.server_close()

        # niezalogowany
        st, d = req("GET", "/api/tickets")
        check("bez tokena -> 401", st == 401, d)

    finally:
        srv.terminate()
        try:
            srv.wait(timeout=10)
        except Exception:
            srv.kill()
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + ("WSZYSTKIE TESTY PRZESZŁY" if ok else "SĄ BŁĘDY — patrz FAIL powyżej"))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
