"""
Migracja danych SQLite -> PostgreSQL (jednorazowa, powtarzalna: z --reset czyści docelową bazę).

  python tools/migrate_sqlite_to_pg.py --src rejestr_usterek.db \
      --dst postgresql://postgres@127.0.0.1:5433/rejestr_test [--reset]

Schemat tworzy aplikacja (db_layer tłumaczy DDL), skrypt tylko kopiuje dane (COPY),
koryguje typy luźne z SQLite, resetuje sekwencje i weryfikuje liczby wierszy
oraz sumy długości kolumn tekstowych/liczbowych.
"""
import argparse
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _qi(n):
    return '"%s"' % n.replace('"', '""')


def _coerce(v, pgtype, stats, tbl, col):
    if v is None:
        return None
    if pgtype in ("bigint", "integer", "smallint"):
        if isinstance(v, (int,)):
            return v
        if isinstance(v, float):
            if v == int(v):
                return int(v)
            stats[(tbl, col, "frac-float->NULL")] = stats.get((tbl, col, "frac-float->NULL"), 0) + 1
            return None
        try:
            return int(str(v).strip())
        except ValueError:
            stats[(tbl, col, "bad-int->NULL")] = stats.get((tbl, col, "bad-int->NULL"), 0) + 1
            return None
    if pgtype == "double precision":
        try:
            return float(v)
        except (TypeError, ValueError):
            stats[(tbl, col, "bad-float->NULL")] = stats.get((tbl, col, "bad-float->NULL"), 0) + 1
            return None
    if pgtype == "bytea":
        if isinstance(v, (bytes, bytearray, memoryview)):
            return bytes(v)
        stats[(tbl, col, "text->bytea")] = stats.get((tbl, col, "text->bytea"), 0) + 1
        return str(v).encode("utf-8")
    if isinstance(v, (bytes, bytearray)):
        stats[(tbl, col, "bytes->text")] = stats.get((tbl, col, "bytes->text"), 0) + 1
        return bytes(v).decode("utf-8", "replace")
    if isinstance(v, str):
        return v.replace("\x00", "")
    return str(v)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--dst", required=True, help="postgresql://user:pass@host:port/db")
    ap.add_argument("--reset", action="store_true", help="wyczyść schemat public w docelowej bazie")
    ap.add_argument("--data-dir", default=os.path.join(ROOT, "pgdev", "rundata"))
    a = ap.parse_args()

    import psycopg
    os.environ["RU_DB_ENGINE"] = "postgres"
    os.environ["RU_DATABASE_URL"] = a.dst
    os.environ.setdefault("RU_DATA_DIR", a.data_dir)
    os.makedirs(os.environ["RU_DATA_DIR"], exist_ok=True)

    if a.reset:
        with psycopg.connect(a.dst, autocommit=True) as c:
            c.execute("DROP SCHEMA public CASCADE")
            c.execute("CREATE SCHEMA public")
        print("[PG] schemat public wyczyszczony")

    import app
    import db_layer
    app.init_db()
    try:
        import schema_audit
        schema_audit.ensure_tables() if hasattr(schema_audit, "ensure_tables") else None
    except Exception as e:
        print("[WARN] schema_audit:", e)
    db_layer.close_pool()

    src = sqlite3.connect("file:%s?mode=ro" % a.src.replace("\\", "/"), uri=True)
    src.text_factory = lambda b: b.decode("utf-8", "replace")
    stables = [r[0] for r in src.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]

    stats = {}
    with psycopg.connect(a.dst) as pg:
        ptables = {r[0] for r in pg.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema='public'")}
        if "sync_ctl" in ptables:
            pg.execute("UPDATE sync_ctl SET v = '-' WHERE k = 'ctx'")
            pg.commit()
        missing = [t for t in stables if t not in ptables]
        if missing:
            print("[WARN] tabele w SQLite bez odpowiednika w PG (pominięte):", missing)
        sync_local = {"sync_ctl", "sync_log"}
        for t in stables:
            if t not in ptables:
                continue
            if t in sync_local:
                print("  %-34s pominięte (metadane instancji sync)" % t)
                continue
            pcols = {r[0]: r[1] for r in pg.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name=%s", (t,))}
            scols = [r[1] for r in src.execute("PRAGMA table_info(%s)" % _qi(t))]
            cols = [c for c in scols if c in pcols]
            extra = [c for c in scols if c not in pcols]
            if extra:
                print("[WARN] %s: kolumny pominięte: %s" % (t, extra))
            pg.execute("TRUNCATE %s" % _qi(t))
            n = 0
            q = "COPY %s (%s) FROM STDIN" % (_qi(t), ", ".join(_qi(c) for c in cols))
            with pg.cursor() as cur, cur.copy(q) as cp:
                for row in src.execute("SELECT %s FROM %s" % (", ".join(_qi(c) for c in cols), _qi(t))):
                    cp.write_row([_coerce(v, pcols[c], stats, t, c) for v, c in zip(row, cols)])
                    n += 1
            if "id" in pcols and pcols["id"] == "bigint":
                pg.execute(
                    "SELECT setval(pg_get_serial_sequence(%s, 'id'), COALESCE((SELECT MAX(id) FROM %s), 1),"
                    " (SELECT MAX(id) FROM %s) IS NOT NULL)" % ("'%s'" % t, _qi(t), _qi(t))
                ) if _has_seq(pg, t) else None
            pg.commit()
            print("  %-34s %8d wierszy" % (t, n))

        pg.commit()
        # synchronizacja: uid/updated_at dla defect_units i ponowny seed logu (dane weszły przez COPY)
        if "sync_ctl" in ptables:
            pg.execute("UPDATE sync_ctl SET v = '' WHERE k = 'ctx'")
            pg.commit()
        import sync_service
        sc = db_layer.connect()
        try:
            sync_service.install(sc)
            sc.execute("DELETE FROM sync_log")
            sync_service.seed(sc)
            sc.commit()
        finally:
            sc.close()
        pg.autocommit = True
        pg.execute("ANALYZE")
        pg.autocommit = False
        print("\n== Weryfikacja ==")
        bad = 0
        for t in stables:
            if t not in ptables or t in sync_local:
                continue
            sc = src.execute("SELECT COUNT(*) FROM %s" % _qi(t)).fetchone()[0]
            pc = pg.execute("SELECT COUNT(*) FROM %s" % _qi(t)).fetchone()[0]
            flag = "" if sc == pc else "  <== RÓŻNICA LICZBY"
            cols = {r[0]: r[1] for r in pg.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name=%s", (t,))}
            for c, ty in cols.items():
                if ty == "double precision":
                    continue
                if ty == "bytea":
                    sl = src.execute("SELECT COALESCE(SUM(LENGTH(%s)),0) FROM %s" % (_qi(c), _qi(t))).fetchone()[0]
                    pl = pg.execute("SELECT COALESCE(SUM(octet_length(%s)),0) FROM %s" % (_qi(c), _qi(t))).fetchone()[0]
                else:
                    if ty in ("text", "character varying", "character"):
                        sl = 0
                        for (v,) in src.execute("SELECT %s FROM %s" % (_qi(c), _qi(t))):
                            if v is None:
                                continue
                            if isinstance(v, (bytes, bytearray, memoryview)):
                                v = bytes(v).decode("utf-8", "replace")
                            sl += len(str(v).replace("\x00", ""))
                    else:
                        try:
                            sl = src.execute("SELECT COALESCE(SUM(LENGTH(CAST(%s AS TEXT))),0) FROM %s" % (_qi(c), _qi(t))).fetchone()[0]
                        except sqlite3.Error:
                            continue
                    pl = pg.execute("SELECT COALESCE(SUM(length(%s::text)),0) FROM %s" % (_qi(c), _qi(t))).fetchone()[0]
                if int(sl) != int(pl):
                    flag += "  [kol. %s: %s vs %s]" % (c, sl, pl)
            if flag:
                bad += 1
                print("  %-34s SQLite=%d PG=%d%s" % (t, sc, pc, flag))
        print("OK — wszystkie tabele zgodne" if not bad else "UWAGA: %d tabel z różnicami" % bad)
    if stats:
        print("\nKorekty typów:")
        for k, v in sorted(stats.items()):
            print("  %s.%s %s: %s" % (k[0], k[1], k[2], v))


def _has_seq(pg, t):
    return pg.execute("SELECT pg_get_serial_sequence(%s, 'id')", (t,)).fetchone()[0] is not None


if __name__ == "__main__":
    main()
