"""
CLI pomocnicze dla synchronizacji przyrostowej i testów (jedna instancja = jeden RU_DATA_DIR / baza).

  python tools/sync_cli.py init
  python tools/sync_cli.py api METHOD /api/path ['{"json":"body"}']     # test client, token admina
  python tools/sync_cli.py sync http://serwer:5050 login haslo           # push + pull z hubem
  python tools/sync_cli.py state                                          # kanoniczny zrzut tabel synchronizowanych
  python tools/sync_cli.py status
  python tools/sync_cli.py reset-identity                                 # po sklonowaniu bazy na inną maszynę

Silnik/baza jak w aplikacji: RU_DB_ENGINE, RU_DATABASE_URL, RU_DATA_DIR.
"""
import hashlib
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")


def _canon_json(txt):
    def canon(o):
        if isinstance(o, dict):
            return {k: canon(v) for k, v in sorted(o.items())}
        if isinstance(o, list):
            return sorted((canon(x) for x in o), key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False))
        return o
    try:
        return json.dumps(canon(json.loads(txt)), sort_keys=True, ensure_ascii=False)
    except Exception:
        return txt


def _state(conn, sync_service):
    out = {}
    for sp in sync_service.SPECS:
        if sp.name == "users":
            continue
        rows = [dict(r) for r in conn.execute("SELECT * FROM %s" % sp.name).fetchall()]
        norm = []
        for r in rows:
            if sp.only_keys and r.get(sp.key) not in sp.only_keys:
                continue
            for c in sp.skip:
                r.pop(c, None)
            for k, v in list(r.items()):
                if isinstance(v, (bytes, bytearray, memoryview)):
                    r[k] = "sha1:" + hashlib.sha1(bytes(v)).hexdigest()
            if sp.name == "lists" and r.get("value"):
                r["value"] = _canon_json(r["value"])
            norm.append(r)
        norm.sort(key=lambda r: str(r.get(sp.key)))
        out[sp.name] = norm
    return out


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    import app
    import sync_service
    if cmd == "init":
        app.init_db()
        print(json.dumps({"ok": True}))
        return
    conn = app.get_db_connection()
    try:
        if cmd == "api":
            admin = conn.execute("SELECT id FROM users WHERE role='admin' ORDER BY username LIMIT 1").fetchone()[0]
            conn.execute("INSERT OR REPLACE INTO auth_tokens (token, user_id, created_at, expires_at) VALUES (?,?,?,?)",
                         ("clitoken", admin, "2026-01-01T00:00:00", "2099-01-01T00:00:00"))
            conn.commit()
            body = json.loads(sys.argv[4]) if len(sys.argv) > 4 else None
            cl = app.app.test_client()
            r = cl.open(sys.argv[3], method=sys.argv[2], json=body,
                        headers={"Authorization": "Bearer clitoken", "X-App-Lang": "pl"})
            print(json.dumps({"status": r.status_code, "data": r.get_json(silent=True)}, ensure_ascii=False))
        elif cmd == "sync":
            sync_service.install(conn)
            rep = sync_service.sync_once(conn, sys.argv[2], sys.argv[3], sys.argv[4])
            print(json.dumps(rep, ensure_ascii=False, default=str))
        elif cmd == "state":
            print(json.dumps(_state(conn, sync_service), ensure_ascii=False, sort_keys=True, default=str))
        elif cmd == "status":
            print(json.dumps(sync_service.status(conn), ensure_ascii=False))
        elif cmd == "reset-identity":
            sync_service.reset_identity(conn)
            print(json.dumps({"instance_id": sync_service.instance_id(conn)}))
        else:
            print(__doc__)
            sys.exit(2)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
