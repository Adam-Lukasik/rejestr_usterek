"""Test trojstronnej synchronizacji plikow Bazy wiedzy przez serwer HTTP.

  python test_kb_sync.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
PORT = 5984
ok = True


def check(name, cond, info=""):
    global ok
    print(("PASS " if cond else "FAIL ") + name + ((" " + str(info)[:300]) if (info and not cond) else ""))
    ok = ok and bool(cond)


def write(root, rel, text):
    path = os.path.join(root, *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def read(root, rel):
    path = os.path.join(root, *rel.split("/"))
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def wait_http(url, timeout=40):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            urllib.request.urlopen(url, timeout=2).read()
            return True
        except Exception:
            time.sleep(0.4)
    return False


def main():
    tmp = tempfile.mkdtemp(prefix="rukbsync_")
    hub_data = os.path.join(tmp, "hub")
    client_kb = os.path.join(tmp, "client", "Baza wiedzy")
    client_data = os.path.join(tmp, "client")
    os.makedirs(hub_data)
    os.makedirs(client_kb)
    shutil.copy(os.path.join(ROOT, "config.json"), os.path.join(hub_data, "config.json"))
    shutil.copy(os.path.join(ROOT, "config.json"), os.path.join(client_data, "config.json"))
    env = dict(os.environ, RU_DATA_DIR=hub_data, RU_HOST="127.0.0.1", RU_PORT=str(PORT),
               RU_NO_AUTOBACKUP="1", PYTHONIOENCODING="utf-8")
    srv = subprocess.Popen([PY, os.path.join(ROOT, "server_main.py")], env=env, cwd=ROOT,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = "http://127.0.0.1:%d" % PORT
    hub_kb = os.path.join(hub_data, "Baza wiedzy")
    try:
        check("hub startuje", wait_http(url + "/api/version"))
        sys.path.insert(0, ROOT)
        import kb_sync_service

        def sync():
            return kb_sync_service.sync_with_server(url, "admin", "admin123", client_kb, client_data, process=False)

        write(client_kb, "PS011871/local.txt", "local A")
        write(hub_kb, "PS012056/remote.txt", "remote B")
        write(client_kb, "PS011871/common.txt", "same")
        write(hub_kb, "PS011871/common.txt", "same")
        write(client_kb, "PS011871/conflict.txt", "local conflict")
        write(hub_kb, "PS011871/conflict.txt", "remote conflict")

        r = sync()
        check("pierwsza sync: upload lokalnego", r["uploaded"] == 1, r)
        check("pierwsza sync: download zdalnego", r["downloaded"] == 1, r)
        check("pierwsza sync: konflikt wykryty", list((r["conflicts"] or {}).keys()) == ["PS011871/conflict.txt"], r["conflicts"])
        check("pierwsza sync: pliki propagowane",
              read(hub_kb, "PS011871/local.txt") == "local A" and read(client_kb, "PS012056/remote.txt") == "remote B")

        write(hub_kb, "PS011871/conflict.txt", "local conflict")
        r = sync()
        check("rozstrzygnięty konflikt znika", not r["conflicts"] and not r["errors"], r)

        write(client_kb, "PS011871/local.txt", "local A v2")
        r = sync()
        check("edycja lokalna uploaduje", r["uploaded"] == 1 and read(hub_kb, "PS011871/local.txt") == "local A v2", r)

        write(hub_kb, "PS012056/remote.txt", "remote B v2")
        r = sync()
        check("edycja zdalna pobiera", r["downloaded"] == 1 and read(client_kb, "PS012056/remote.txt") == "remote B v2", r)

        os.remove(os.path.join(client_kb, "PS011871", "local.txt"))
        r = sync()
        check("usunięcie lokalne kasuje na hubie", r["deleted_remote"] == 1 and read(hub_kb, "PS011871/local.txt") is None, r)

        os.remove(os.path.join(hub_kb, "PS012056", "remote.txt"))
        r = sync()
        check("usunięcie zdalne przenosi lokalny do .kb_removed",
              r["removed_local"] == 1 and read(client_kb, "PS012056/remote.txt") is None
              and os.path.exists(os.path.join(client_data, ".kb_removed")), r)

        write(hub_kb, "PS011871/edit-del.txt", "remote v1")
        sync()
        write(hub_kb, "PS011871/edit-del.txt", "remote v2")
        os.remove(os.path.join(client_kb, "PS011871", "edit-del.txt"))
        r = sync()
        check("delete-vs-edit zostaje konfliktem",
              (r["conflicts"] or {}).get("PS011871/edit-del.txt", {}).get("type") == "local_delete_remote_edit", r)
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=8)
        except subprocess.TimeoutExpired:
            srv.kill()
        shutil.rmtree(tmp, ignore_errors=True)
    print("RESULT", "OK" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
