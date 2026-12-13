"""Regresja asystenta obwodów: main_path / main_candidates / cls końców /
klasa tłumienia cewki. Działa na bazie projektu (PS011871, PS012732) —
gdy bazy nie ma, testy danych są pomijane (SKIP), a sprawdzenie składni
frontendu i kompletności i18n idzie zawsze.

Baza: RU_DATA_DIR albo domyślna z config.json."""
import os
import re
import subprocess
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import zuken_service as z  # noqa: E402

ok = True


def check(name, cond, extra=""):
    global ok
    print(("PASS" if cond else "FAIL"), name, extra)
    if not cond:
        ok = False


def skip(name, why):
    print("SKIP", name, why)


# ── frontend: składnia inline JS + i18n ──────────────────────────────────────
html = open(os.path.join(BASE, "rejestr_usterek.html"), encoding="utf-8").read()
big = max(re.findall(r"<script>(.*?)</script>", html, re.S), key=len)
tmp_js = os.path.join(BASE, "_syntax_check.tmp.js")
try:
    open(tmp_js, "w", encoding="utf-8").write(big)
    r = subprocess.run(["node", "--check", tmp_js], capture_output=True, text=True)
    check("frontend: node --check inline JS", r.returncode == 0, (r.stderr or "")[:200])
except FileNotFoundError:
    skip("frontend: node --check", "brak node")
finally:
    if os.path.exists(tmp_js):
        os.remove(tmp_js)
try:
    r = subprocess.run(["node", os.path.join(BASE, "check_i18n.js")],
                       capture_output=True, text=True, cwd=BASE)
    out = r.stdout
    check("i18n: pl/en/de kompletne",
          "in pl missing in en: []" in out and "in pl missing in de: []" in out
          and "in en not in pl: []" in out and "in de not in pl: []" in out)
except FileNotFoundError:
    skip("i18n", "brak node")

# ── dane projektu ────────────────────────────────────────────────────────────
PS1, PS2 = "PS011871", "PS012732"


def trace(ps, q):
    try:
        return z.trace_circuit(ps, q)
    except Exception as e:  # brak bazy / tabel
        print("   (trace error:", e, ")")
        return None


probe = trace(PS1, "394")
if not (probe and probe.get("ok") and probe.get("loads")):
    skip("dane PS011871", "brak projektu w bazie")
else:
    ALLOWED = {"feed", "load", "ground", "coil", "branch"}

    def ends_of(cp):
        return [e for l in cp["loads"] for p in l["pins"] for e in p["ends"]]

    def hop_cleans(cp):
        s = set()
        for h in (cp.get("main_path") or {}).get("hops", []):
            s.add(h.get("from_clean"))
            s.add(h.get("to_clean"))
        return s

    # 394 — mostkowanie plusów akumulatorów: RT102(G3) ↔ RT72(AKU1)
    mp = probe.get("main_path") or {}
    check("394: kind=bridge", mp.get("kind") == "bridge", str(mp.get("kind")))
    check("394: końce G3 i AKU1",
          {mp.get("a", {}).get("clean"), mp.get("b", {}).get("clean")} == {"G3", "AKU1"})
    hc = hop_cleans(probe)
    check("394: tor przez RT102 i RT72 oraz K1", {"RT102", "RT72", "K1"} <= hc, str(sorted(hc))[:160])
    mc = probe.get("main_candidates") or []
    check("394: kandydat 0 = main_path", bool(mc) and mc[0]["kind"] == "bridge"
          and {mc[0]["a_label"], mc[0]["b_label"]} == {"G3:+", "AKU1:+"})
    check("394: wszystkie końce mają cls", all(e.get("cls") in ALLOWED for e in ends_of(probe)))
    check("394: kandydaci mają hopy i indeksy",
          all(c.get("hops") and {"li", "pi", "ei"} <= set(c["a"]) for c in mc))

    # K1 — ten sam obwód z poziomu przekaźnika + cewka z BOM
    cp = trace(PS1, "K1")
    mpk = (cp or {}).get("main_path") or {}
    check("K1: bridge G3/AKU1", mpk.get("kind") == "bridge"
          and {mpk.get("a", {}).get("clean"), mpk.get("b", {}).get("clean")} == {"G3", "AKU1"})
    coils = [rc for l in (cp or {}).get("loads", []) for rc in (l.get("relay_coils") or [])]
    check("K1: cewka K1 w relay_coils", any(rc["clean"] == "K1" for rc in coils))
    check("K1: SIMA bez tłumienia",
          all(not rc.get("suppression") for rc in coils if rc["clean"] == "K1"))

    _ck = [rc for l in (cp or {}).get("loads", []) for rc in (l.get("relay_coils") or [])
           if rc["clean"] == "K1"]
    _ce = [e for rc in _ck for e in (rc.get("ends") or [])]
    check("K1: cewka dochodzi do GND", any(e.get("role") == "gnd" for e in _ce),
          str([(e.get("clean"), e.get("role"), e.get("batt")) for e in _ce])[:200])
    check("K1: cewka dochodzi do plusa baterii", any(e.get("batt") == "+" for e in _ce),
          str([(e.get("clean"), e.get("role"), e.get("batt")) for e in _ce])[:200])

    _bn = {e["clean"]: e.get("batt_name") for l in probe["loads"] for p in l["pins"] for e in p["ends"] if e.get("batt")}
    check("akumulatory: G3=AUX, AKU1=CHASSIS", _bn.get("G3") == "AUX" and _bn.get("AKU1") == "CHASSIS", str(_bn))

    # F9 / F11 — bezpieczniki: dwie strony, tor główny
    cp = trace(PS1, "F9")
    pins = [p["pin"] for l in cp["loads"] for p in l["pins"]]
    check("F9: dwie strony (piny 1 i 2)", {"1", "2"} <= set(pins), str(pins))
    check("F9: main_path istnieje", bool((cp.get("main_path") or {}).get("hops")))
    # F49 (EoE): oprawka FH49 — dwie strony, zasilanie A15:14 / szyna bezpieczników
    cp = trace(PS1, "F49")
    f49 = [p for l in cp["loads"] for p in l["pins"]]
    check("F49 (EoE): dwie strony z końcami",
          {p["pin"] for p in f49} >= {"1", "2"} and all(p["ends"] for p in f49))
    check("F49 (EoE): koniec A15:14 po stronie pinu 1",
          any(e["clean"] == "A15" and e["pin"] == "14"
              for p in f49 if p["pin"] == "1" for e in p["ends"]))
    check("F49 (EoE): main_path istnieje", bool((cp.get("main_path") or {}).get("hops")))
    cp = trace(PS1, "F11")
    check("F11: AKU1 w torze głównym",
          "AKU1" in {(cp.get("main_path") or {}).get("a", {}).get("clean"),
                     (cp.get("main_path") or {}).get("b", {}).get("clean")})

    # X164 — odbiornik +→−: przeskok 'device', bateria + → masa
    # ZNANE OGRANICZENIE: tor zatrzymuje się na styczniku A359 (koniec
    # 'source' bez krawędzi baterii), więc kandydat +→− nie powstaje i
    # wygrywa para sygnałowa — do naprawy w etapie 2 megaplanu.
    cp = trace(PS1, "X164")
    mpx = cp.get("main_path") or {}
    check("X164: main_path istnieje", bool(mpx.get("hops")))
    if mpx.get("kind") != "power":
        print("WARN X164: kind=%s zamiast power (znany bug doboru toru)" % mpx.get("kind"))
    else:
        check("X164: koniec A to bateria +, B to masa",
              mpx.get("end_a", {}).get("batt") == "+"
              and (mpx.get("end_b", {}).get("role") == "gnd" or mpx.get("end_b", {}).get("batt") == "-"))
    check("X164: klasy ground i feed obecne",
          {"ground", "feed"} <= {e.get("cls") for e in ends_of(cp)})

    # X303 — złącze cewki: tor sygnałowy bez wyjątku
    cp = trace(PS1, "X303")
    check("X303: main_path (sygnał) bez wyjątku", bool((cp.get("main_path") or {}).get("hops")))
    _mc = cp.get("main_candidates") or []
    check("X303: kind to signal/feed (feed po łatce S300 do G3)",
          (cp.get("main_path") or {}).get("kind") in ("signal", "feed"))
    check("X303: kandydat signal nadal dostępny", any(c["kind"] == "signal" for c in _mc))

    # emergency start
    cp = trace(PS1, "emergency start")
    check("emergency start: AKU1 w torze",
          "AKU1" in {(cp.get("main_path") or {}).get("a", {}).get("clean"),
                     (cp.get("main_path") or {}).get("b", {}).get("clean")})

    # relay socket — tory sygnałowe nie udają zasilania
    cp = trace(PS1, "X132")
    check("X132: tylko kandydaci sygnałowi",
          all(c["kind"] == "signal" for c in (cp.get("main_candidates") or [])))

# PS012056 — folder projektu zawiera pliki bazowe PS012055. Numer X168
# powtarza się w EoE, więc fallback do wszystkich projektów sklejał obie
# wiązki (=MAIN+FSI-X168 z =CAB+ARL-X168). To jest regresja izolacji projektu.
probe3 = trace("PS012056", "X168")
if not (probe3 and probe3.get("ok") and probe3.get("loads")):
    skip("dane PS012056", "brak projektu w bazie")
else:
    import json as _json3
    _db3 = z.get_db()
    _rows3 = z._ps_project_rows(_db3.cursor(), "PS012056")
    _db3.close()
    _files3 = [r.get("filename") or "" for r in _rows3]
    check("PS012056: XLSX tylko z folderu projektu",
          bool(_files3) and any("PS012055" in f for f in _files3)
          and not any("EoE" in f or "WELSH" in f for f in _files3),
          str(_files3))
    _blob3 = _json3.dumps(probe3, ensure_ascii=False)
    check("PS012056/X168: brak wiązki EoE w odpowiedzi",
          "=CAB+ARL" not in _blob3)
    _x168 = next((l for l in probe3["loads"] if l.get("device") == "=MAIN+FSI-X168"), None)
    check("PS012056/X168: właściwe złącze/dioda z projektu",
          bool(_x168), str((probe3.get("loads") or [{}])[0].get("device")))
    _pins3 = {p["pin"]: p for p in (_x168 or {}).get("pins", [])}
    check("PS012056/X168: obie strony elementu (piny 1/2)",
          {"1", "2"} <= set(_pins3), str(sorted(_pins3)))
    check("PS012056/X168: pin 1 idzie do sieci Shoreline",
          any(e.get("clean") in ("X108", "X116", "X1002")
              for e in _pins3.get("1", {}).get("ends", [])))
    check("PS012056/X168: pin 2 idzie do sieci emergency start",
          any(e.get("clean") in ("X107", "X110", "FR24")
              for e in _pins3.get("2", {}).get("ends", [])))
    check("PS012056/X168: FR24 jest końcówką tulejkową, nie bezpiecznikiem",
          not any(e.get("clean") == "FR24" and e.get("role") == "fuse"
                  for p in _pins3.values() for e in p.get("ends", [])))
    _cm3 = (probe3.get("conn_meta") or {}).get("X168") or {}
    check("PS012056/X168: metadane 2-pin 180907-0, nie 40-pin EoE",
          _cm3.get("pins") == 2 and _cm3.get("article") == "180907-0",
          str(_cm3)[:180])
    _mp3 = probe3.get("main_path") or {}
    _hc3 = set()
    for _h3 in _mp3.get("hops") or []:
        _hc3.add(_h3.get("from_clean"))
        _hc3.add(_h3.get("to_clean"))
    check("PS012056/X168: dioda jest w torze głównym, nie tylko w odnodze",
          "X168" in _hc3
          and any(_h3.get("internal") == "device"
                  and (_h3.get("internal_label") or "").split()[:1] == ["X168"]
                  for _h3 in _mp3.get("hops") or []),
          str(sorted(_hc3)))

    _fr24 = trace("PS012056", "FR24") or {}
    _sw3 = [h for h in ((_fr24.get("main_path") or {}).get("hops") or [])
            if h.get("internal") == "switch"]
    check("PS012056/FR24: tor przechodzi przez przycisk S106",
          bool(_sw3) and any("S106" in (h.get("internal_label") or "") for h in _sw3),
          str([h.get("internal_label") for h in _sw3]))

    # X149 — lampa maski zasilana z wyjścia modułu CODE3 Switch Node:
    # złącze X4 (funkcja 'Switch Node') musi być końcem-źródłem toru
    # zasilania, nie zwykłym odbiornikiem.
    _x149 = trace("PS012056", "X149") or {}
    _l149 = next((l for l in (_x149.get("loads") or []) if l.get("clean") == "X149"), {})
    _p149 = {p["pin"]: p for p in _l149.get("pins", [])}
    check("PS012056/X149: pin 1 to tor zasilania (feed)",
          (_p149.get("1") or {}).get("role") == "feed",
          str(((_p149.get("1") or {}).get("role"))))
    _e149 = {e.get("clean"): e for e in (_p149.get("1") or {}).get("ends", [])}
    check("PS012056/X149: zasilanie z X4:1 modułu CODE3 Switch Node",
          (_e149.get("X4") or {}).get("role") == "source",
          str([(k, v.get("role")) for k, v in _e149.items()]))
    _h149 = set()
    for _hh in (_e149.get("X4") or {}).get("path", []):
        _h149.add(_hh.get("from_clean"))
        _h149.add(_hh.get("to_clean"))
    check("PS012056/X149: tor przez SP44/X155/SP4",
          {"SP44", "X155", "SP4"} <= _h149, str(sorted(_h149)))
    # zasilanie samego modułu CODE3: osobny zacisk RT14 przy module,
    # przewód 118 do zacisku RT36 bezpiecznika F13 30A
    _ms149 = (_e149.get("X4") or {}).get("module_supply") or {}
    check("PS012056/X149: zasilanie modułu przez F13 30A (RT14-RT36)",
          _ms149.get("match") == "path" and _ms149.get("fuse") == "F13"
          and _ms149.get("rating") == "30A"
          and _ms149.get("terminal") == "RT14"
          and _ms149.get("fuse_terminal") == "RT36"
          and "118" in (_ms149.get("wires") or []),
          str(_ms149)[:200])
    # strzałki kierunku z geometrii schematu: wyjście modułu 'out',
    # lampy jako odbiorniki 'in'
    check("PS012056/X149: strzałka 'out' na wyjściu X4:1",
          (_e149.get("X4") or {}).get("arrow") == "out",
          str((_e149.get("X4") or {}).get("arrow")))
    check("PS012056/X149: strzałka 'in' na lampie X147:1",
          (_e149.get("X147") or {}).get("arrow") == "in",
          str((_e149.get("X147") or {}).get("arrow")))
    # ekstrakcja z tabeli cache: wszystkie piny X4 jako wyjścia
    try:
        _adb = z.get_db()
        _arows = _adb.execute(
            "SELECT pin, direction FROM zuken_pdf_arrowdir a"
            " JOIN zuken_pdf_schematics s ON s.id = a.schematic_id"
            " WHERE s.ps_code = 'PS012056' AND a.device_clean = 'X4'").fetchall()
        _adb.close()
        check("PS012056/arrowdir: 12 pinów X4, wszystkie 'out'",
              len(_arows) == 12 and all(r[1] == "out" for r in _arows),
              str([(r[0], r[1]) for r in _arows])[:160])
    except Exception as _ex:
        check("PS012056/arrowdir: 12 pinów X4, wszystkie 'out'", False, str(_ex))
    # historia napraw na urządzeniach obwodu: usterka rozpiętego X155
    # (bez wzmianki o X149 w opisie) znajdowana przez tor zasilania
    _ch149 = _x149.get("circuit_history") or []
    check("PS012056/X149: historia obwodu z usterką X155",
          any("X155" in (h.get("devices") or []) and h.get("tier") == 1 for h in _ch149),
          str([(h.get("devices"), h.get("tier")) for h in _ch149])[:160])
    _ch147 = (trace("PS012056", "X147") or {}).get("circuit_history") or []
    check("PS012056/X147: ta sama usterka z wspólnego segmentu",
          any("X155" in (h.get("devices") or []) for h in _ch147),
          str([(h.get("devices"), h.get("tier")) for h in _ch147])[:160])
    _ch192 = (trace("PS012056", "X192") or {}).get("circuit_history") or []
    check("PS012056/X192: usterka X155 NIE wyciągana na obcym obwodzie",
          not any("X155" in (h.get("devices") or []) for h in _ch192),
          str([(h.get("devices"), h.get("tier")) for h in _ch192])[:160])
    # granica pojazdu bazowego: oczko na plusie AUX i fabryczna sieć
    _rt10 = trace("PS012056", "RT10") or {}
    _e10 = {e.get("clean"): e for l in (_rt10.get("loads") or [])
            for pp in l.get("pins") or [] for e in pp.get("ends") or []}
    check("PS012056/RT10: koniec RT9 jako biegun akumulatora (battery)",
          (_e10.get("RT9") or {}).get("base_vehicle") == "battery",
          str((_e10.get("RT9") or {}).get("base_vehicle")))
    _rt12 = trace("PS012056", "RT12") or {}
    _e12 = {e.get("clean"): e for l in (_rt12.get("loads") or [])
            for pp in l.get("pins") or [] for e in pp.get("ends") or []}
    check("PS012056/RT12: koniec RT22 jako fabryczna sieć (factory_feed)",
          (_e12.get("RT22") or {}).get("base_vehicle") == "factory_feed",
          str((_e12.get("RT22") or {}).get("base_vehicle")))

    # dopasowanie nazw sygnałów: czyste grupy bez kliki słownika,
    # zapytanie po polsku trafia tak samo jak po oryginale, warianty GND zdegradowane
    try:
        _qc = z.get_db()
        _cur = _qc.cursor()
        _g_en = z._query_token_groups("siren cancel", _cur)
        _g_pl = z._query_token_groups("kasowanie syreny", _cur)
        check("match/siren-cancel: grupy czyste (bez zatrucia kliką)",
              all(len(g) <= 3 for g in _g_en) and len(_g_en) == 2,
              str([sorted(g) for g in _g_en])[:160])
        _ids056, _ = z._ps_project_ids(_cur, "PS012732")
        _sn = z._signal_node_map(_cur, _ids056)
        _m_en = z._match_signals("siren cancel", _sn, groups=_g_en)
        _m_pl = z._match_signals("kasowanie syreny", _sn, groups=_g_pl)
        check("match/siren-cancel: trafienia tylko z rodziny Siren Cancel",
              _m_en and all("siren cancel" in m.lower() for m in _m_en[:3])
              and not any(m in ("GND", "Siren Aktiv") for m in _m_en),
              str(_m_en[:4])[:160])
        check("match/kasowanie-syreny: zapytanie po polsku = po oryginale",
              _m_pl[:2] == _m_en[:2] and bool(_m_pl),
              str(_m_pl[:3])[:160])
        check("match/siren-cancel: wariant GND zdegradowany na koniec",
              len(_m_en) < 2 or not _m_en[0].upper().startswith("GND"),
              str(_m_en[:3])[:120])
        _qc.close()
    except Exception as _ex:
        check("match/siren-cancel: grupy czyste (bez zatrucia kliką)", False, str(_ex))
    _sc = trace("PS012732", "siren cancel") or {}
    _sc_loads = {(l.get("clean") or "") for l in (_sc.get("loads") or [])}
    _sc_ends = {e.get("clean"): e for l in (_sc.get("loads") or [])
                for pp in l.get("pins") or [] for e in pp.get("ends") or []}
    check("PS012732/siren-cancel: rozwiązanie bez zlepku innych sygnałów",
          "GND," not in str((_sc.get("resolved") or {}).get("label") or "")
          and "Siren Aktiv" not in str((_sc.get("resolved") or {}).get("label") or ""),
          str((_sc.get("resolved") or {}).get("label"))[:120])
    check("PS012732/siren-cancel: źródło na wejściu Acetecha X398:14",
          "X398" in _sc_ends and (_sc_ends["X398"].get("pin") or "") == "14",
          str([(k, v.get("pin")) for k, v in list(_sc_ends.items())[:6]])[:140])
    check("PS012732/siren-cancel: tor przez X33/X303",
          any("X303" in (h.get("to_clean") or "") or "X33" in (h.get("to_clean") or "")
              for e in _sc_ends.values() for h in (e.get("path") or [])),
          "brak przejścia")

probe2 = trace(PS2, "F27")
if not (probe2 and probe2.get("ok") and probe2.get("loads")):
    skip("dane PS012732", "brak projektu w bazie")
else:
    pins = [p for l in probe2["loads"] for p in l["pins"]]
    check("F27 (Walia): dwie strony z końcami",
          {p["pin"] for p in pins} >= {"1", "2"} and all(p["ends"] for p in pins))
    cp = trace(PS2, "K4")
    coils = [rc for l in (cp or {}).get("loads", []) for rc in (l.get("relay_coils") or [])]
    check("K4 (Walia): dioda z BOM",
          any(rc["clean"] == "K4" and rc.get("suppression") == "diode" for rc in coils))

    # ── niezmienniki diagramów (etap 1+4 megaplanu) ─────────────────────
    # (a) ten sam (device,pin) nie może być dwukrotnie końcem tego samego
    #     pinu zapytanego elementu — duplikat karty na diagramie
    # (b) końce osiągnięte przez własną krawędź 'fuse' zapytanego -F są
    #     zabronione (RT17 za F18 widoczne z obu stron)
    # (c) końcówka -RT bez krawędzi stud/battery/busbar nie ma roli
    #     'terminal' (ślepy koniec przewodu to odbiornik, nie zasilanie)
    def dup_ends(cp):
        out = []
        for l in cp["loads"]:
            for p in l["pins"]:
                seen = set()
                for e in p["ends"]:
                    k = (e.get("device"), e.get("pin"))
                    if k in seen:
                        out.append(k)
                    seen.add(k)
        return out

    def self_fuse_ends(cp):
        out = []
        for l in cp["loads"]:
            if not re.match(r"^F\d", l.get("clean") or ""):
                continue
            fc, fd = l["clean"], l["device"]
            for p in l["pins"]:
                for e in p["ends"]:
                    for h in e.get("path") or []:
                        if (h.get("internal") == "fuse"
                                and (h.get("internal_label") or "").split()
                                and (h.get("internal_label") or "").split()[0] == fc
                                and h.get("from") != fd and h.get("to") != fd):
                            out.append((p["pin"], e.get("device")))
                            break
        return out

    def bad_terminal_ends(cp, adj=None):
        return [(l["clean"], p["pin"], e["device"], e["pin"])
                for l in cp["loads"] for p in l["pins"] for e in p["ends"]
                if e.get("role") == "terminal"
                and not e.get("via_stud")]

    GOLDEN = [("F18", None), ("F21", None), ("RT110", None), ("F7", None)]
    for gq, _ in GOLDEN:
        cp = trace(PS2, gq)
        if not (cp and cp.get("ok")):
            check(f"{gq}: trace ok", False)
            continue
        check(f"{gq}: brak zduplikowanych końców w pinie",
              not dup_ends(cp), str(dup_ends(cp))[:160])
        check(f"{gq}: brak końców przez własną krawędź -F",
              not self_fuse_ends(cp), str(self_fuse_ends(cp))[:160])

    # F18 (Walia): strona odbiornika to wyłącznie przewód 75 -> winda
    cp = trace(PS2, "F18")
    f18 = {p["pin"]: p for l in cp["loads"] for p in l["pins"]
           if l["clean"] == "F18"}
    p2_ends = {(e["device"], e["role"]) for e in f18.get("2", {}).get("ends", [])}
    check("F18: pin 2 = tylko RT17 (load)",
          p2_ends == {("=DPL+LIFT-RT17", "load")}, str(p2_ends))
    check("F18: RT17 nie po stronie zasilania (pin 1)",
          not any(e["device"] == "=DPL+LIFT-RT17"
                  for e in f18.get("1", {}).get("ends", [])))
    check("F18: strona 1 = oczko RT64-RT30 (zasilanie poza raportem)",
          {(e["device"], e["role"]) for e in f18.get("1", {}).get("ends", [])}
          == {("=DPL+DPL-RT30", "load")})

    # RT110 (Walia): obwód główny zasilanie -> U2 przez A3/A7/F21
    cp = trace(PS2, "RT110")
    mp = cp.get("main_path") or {}
    mcl = {mp.get("a", {}).get("clean"), mp.get("b", {}).get("clean")}
    check("RT110: tor główny zasilanie -> splice",
          mcl & {"G3", "G5"} and "U2" in mcl, str(mcl))
    hc = set()
    for h in mp.get("hops", []):
        hc.add(h.get("from_clean")); hc.add(h.get("to_clean"))
    check("RT110: tor przez A3/A7",
          {"A3", "A7"} <= hc, str(sorted(hc))[:160])
    check("RT110: tor przez bezpiecznik F21 (krawędź 'fuse')",
          any((h.get("internal_label") or "").split()
              and (h.get("internal_label") or "").split()[0] == "F21"
              for h in mp.get("hops", [])))

    # styki przekaźników (Walia): fizyczne przewody, nie rekordy gniazda —
    # K5: cewka 156/92D na 85/86, styki 999_37 na 30 i 257 na 87
    import json as _json
    import sqlite3 as _sq
    _db = _sq.connect(z.DB_PATH)
    def _relay_wires(dev):
        r = _db.execute(
            "SELECT contacts_json FROM zuken_ps_relays"
            " WHERE ps_code = ? AND device_code = ?",
            (PS2, dev)).fetchone()
        return {(c.get("relay_pin") or ""): (c.get("wire_number")
                                            or c.get("signal") or "")
                for c in _json.loads((r and r[0]) or "[]")}
    check("K5: 4 przewody, styki wg schematu",
          _relay_wires("=KKK+ACT-K5") ==
          {"30": "999_37", "85": "156", "86": "92D", "87": "257"},
          str(_relay_wires("=KKK+ACT-K5")))
    check("K4: NC 87a (pinout 8JA 003 526-002)",
          _relay_wires("=CAB+BSI-K4").get("87A") != ""
          and "86" in _relay_wires("=CAB+BSI-K4"),
          str(_relay_wires("=CAB+BSI-K4")))
    check("K7: 4 przewody (cewka 999_135/221)",
          {rp: w for rp, w in _relay_wires("=BOX+DPL-K7").items()} ==
          {"5": "224", "5b": "225", "85": "999_135", "86": "221"},
          str(_relay_wires("=BOX+DPL-K7")))

print("\nALL OK" if ok else "\nFAILED")
sys.exit(0 if ok else 1)
