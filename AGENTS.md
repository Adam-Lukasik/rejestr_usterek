# Rejestr Usterek — kontekst dla agenta

## Co to jest

Lokalna aplikacja desktopowa (Flask + WebView2) do rejestru usterek i diagnostyki
serwisowej maszyn. Frontend to jeden duży plik `rejestr_usterek.html`
(HTML+CSS+JS inline). Backend: `app.py` (Flask, port 5050), `zuken_service.py`
(import danych Zuken E3: schematy, przewody, BOM, listy połączeń),
`backup_service.py` (pakiety backup/eksport), `desktop_web.py` (okno WebView2).

Wersja wielojęzykowa: `SUPPORTED_LANGS = ("pl", "en", "de")`, tłumaczenia w
`translations.js`, weryfikacja kompletności kluczy: `node check_i18n.js`.

## Uruchamianie

- `uruchom_nowe_ui.bat` — wykrywa Pythona: `python-embed\<WinPython>\python\python.exe`,
  potem `python\`, `venv\`, systemowy. Do-instaluje `requirements.txt`, startuje
  `desktop_web.py --local` przez `pythonw.exe`.
- Interpreter skonfigurowany w `.vscode/settings.json`:
  `${workspaceFolder}/python-embed/WPy64-312101/python/python.exe` (nie w repo).
- Baza: `rejestr_usterek.db` (SQLite, ~91 MB) — ścieżka w `config.json` → `DB_PATH`.
- Auto-backupy: `backup_service.py` → `backups/`, konfiguracja w `config.json`
  (`AUTO_BACKUP_*`).

## Dystrybucja dla techników (build skompilowany + updater)

- **Build:** `uruchom_release.bat` → `tools/build_release.py` (venv z Nuitką w `venv/`):
  `pip install -r requirements.txt` + `tools/check_build_deps.py` (twarde
  sprawdzenie zależności venv — Nuitka po cichu pomija moduły nieobecne
  w venv; incydent 2.11: paczki ≤2.2.0 nie miały `pypdf` mimo requirements,
  bo venv był starszy niż wpis w requirements) → check_i18n → eksport danych
  systemowych → minifikacja frontendu → kompilacja Nuitka `--standalone`
  (gcc/MinGW pobierany 1×) → **self-check exe** (`RejestrUsterek.exe
  --selfcheck <plik>` importuje wszystkie wymagane moduły, kod wyjścia ≠0
  lub `ok:false` = STOP builda; w działającej aplikacji to samo daje
  `GET /api/selfcheck`) → `build/release/RejestrUsterek/`
  → ZIP + `latest.json` w `build/dist/`; `--deploy <udział>` kopiuje na NAS,
  `--skip-nuitka`/`--skip-tests`/`--no-minify`/`--console` do testów.
- **Układ pakietu:** `RejestrUsterek\{app\, data\, Updater.exe}` — `app/` jest
  podmieniane w całości przy update, `data/` (baza, config, Baza wiedzy) nietknięte.
- **Ścieżki:** `STATIC_DIR` (zasoby kodu) i `DATA_DIR` (dane) przez env
  `RU_STATIC_DIR`/`RU_DATA_DIR`/`RU_PKG_DIR` ustawiane w `desktop_web.py`
  (wykrycie builda: `__compiled__`/`sys.frozen`); w dev oba = katalog repo.
- **Updater:** `tools/updater.py` → `Updater.exe` (onefile); podmienia `app/` po
  zakończeniu procesu, status w `data/updates/update_status.json` (czytany raz
  przez UI po restarcie). Endpointy: `/api/version`, `/api/update/check|apply|status`.
  Źródło paczek: `UPDATE_SHARE` w config.json (udział SMB `...\updates` z
  `latest.json`; alternatywnie URL http(s)).
- **Migracje danych:** `migrations/NNNN_*.sql` w paczce, aplikowane przez
  `_run_migrations()` w `init_db` → tabela `schema_migrations`. Skrypty idempotentne;
  `tools/export_migrations.py` eksportuje tabele systemowe (`zuken_conn_pinouts`,
  `zuken_query_aliases`, `zuken_translations` — lista `SYSTEM_TABLES`) z dev-bazy jako
  `CREATE IF NOT EXISTS` + `DELETE`+`INSERT` — zmiany w UI u Adama lecą do
  wszystkich baz z aktualizacją. Uwaga: pełny DELETE na pinoutach/aliasach
  usuwa wiersze dopisane lokalnie w innej bazie — przed update na obcej bazie
  zrzut przez `tools/zabezpiecz_systemowe.py dump|diff|restore`.
- **Delta Bazy wiedzy:** `tools/kb_push.py --dest \\NAS\RejestrUsterek` wysyła
  zmiany do `<udział>/kb/` + `kb_manifest.json`; klient `POST /api/kb-sync`
  (przycisk w ustawieniach backupu) dociąga deltę (stan w `data/.kb_sync_state.json`,
  usunięte → `data/.kb_removed/`).
- **Zdjęcia komponentów w paczce:** `Baza wiedzy/zdjecia_komponentow/` jest
  kopiowane do `app/zdjecia_komponentow/` przy buildzie — lookup w
  `find_local_component_image` i `/api/zuken/bom/image/` (przez
  `resolve_bom_image_path`) sprawdza lokalny katalog danych i pakiet —
  **wygrywa nowszy plik (mtime)**, przy remisie lokalny. Update ze świeżym
  zdjęciem przykrywa stare pobrane u klienta; późniejszy upload/fetch
  użytkownika znowu wygrywa.
- **Wersja:** stała `VERSION` w `app.py` — bump przed każdym buildem.
  Odrębna stała `DATA_VERSION` (epoka danych): podbić TYLKO gdy wydanie
  wymaga ponownej generacji zestawień Zuken + skanu kontroli (nowe/
  zmienione detektory, format cache PDF, łatki). Frontend pokazuje
  adminowi modal odświeżania (`checkPostUpdateRefresh`), gdy
  `app_state.data_version` < `DATA_VERSION`; brak klucza przy danych
  w bazie → 0 (wymusza), przy pustej bazie → od razu bieżąca epoka.
  Koniec/Pomiń: `POST /api/zuken/post_update/finish`.
- **DevTools wyłączone** domyślnie (pywebview `debug=False` → AreDevToolsEnabled,
  skróty i menu kontekstowe off); frontend i tak serwowany po localhost —
  realna ochrona = minifikacja. Backend .py nie wchodzi do paczki (binarka Nuitka).
- **Sekrety:** `secrets.json` (gitignored, per-instalacja) nadpisuje klucze
  z `config.json` — trzyma `SMTP.PASSWORD`/`USER`. Stare hasło Gmail jest w
  historii git → **do zrotowania**. Szablon configu w paczce: `HOST=127.0.0.1`,
  SMTP wyłączone, bez haseł.

## Struktura danych / katalogi poza gitem

- `rejestr_usterek.db` — baza SQLite (gitignored)
- `Baza wiedzy/` — PDF-y schematów Zuken, dokumenty projektu (~658 MB, gitignored).
  Schemat E3 = PDF na poziomie głównym folderu PS lub z kodem PS w nazwie
  (`doc_kind='schematic'`); PDF w podfolderze bez kodu PS = `doc_kind='manual'`
  (slot „Dokumentacja urządzeń" w checkliście KB, upload trafia do
  podfolderu `Dokumentacje urzadzen` przez parametr `subdir` w
  `/api/zuken/kb/<ps>/upload`). Reguła: `_kb_pdf_is_schematic` w zuken_service.
  `zuken_pdf_schematics.filepath` przechowuje ścieżki WZGLĘDNE względem
  `BAZA_WIEDZY_DIR` (np. `PS012732` + os.sep + `Acetech` + `x.pdf`) — baza
  przenośna między maszynami; konwersja: `_kb_rel` (zapis), `_kb_abs`/
  `resolve_kb_filepath` (odczyt, heal_db naprawia wpis); migracja abs->rel
  przy starcie w `init_zuken_tables` (także stare ścieżki z innej maszyny —
  po markerze 'Baza wiedzy' w ścieżce). Porównując z dyskiem ZAWSZE przez `_kb_abs`.
  Stan plików KB: tabela `zuken_kb_files` (manifest rozmiar+mtime po przetworzeniu,
  zapis w `_kb_manifest_mark`; jednorazowe zasianie z istniejącego indeksu w
  `_kb_manifest_load`). `get_ps_kb_files_status` zwraca `documents[].state`
  (new/changed/ok), `sync` (new/changed/removed/relocated/needs_processing) i
  `next_steps`. `kb_cleanup_orphans` (wołane z `process_ps_knowledge_base`) kasuje
  wpisy indeksu/importów plików nieobecnych w folderze PS (dopasowanie po NAZWIE,
  nie ścieżce) i poprawia stare ścieżki; nic nie robi przy pustym/nieobecnym folderze.
  `Baza wiedzy/Komponenty/` — dokumentacja komponentów (katalogi TE, rysunki, specyfikacje),
  stała `KB_COMPONENTS_DIR`; NIE jest projektem PS (pominięty w liście projektów), PDF-y
  indeksowane przez `sync_all_knowledge_base` jako `doc_kind='manual'`, category 'Komponenty',
  bez PS. `index_zuken_pdf` przy trafieniu w cache odświeża metadane (typ/kategoria/ścieżka/PS).
  Modal „Baza wiedzy projektu” (`modal-kb-files`): baner statusu u góry (`renderKbBanner`:
  stan, chipy nowe/zmienione/usunięte, kroki z `next_steps`, akcje Wgraj brakujące /
  Przetwórz (N) / Odśwież / Otwórz folder), zwinięte wiersze typów (`renderKbChecklist`),
  zwinięta lista wszystkich plików z badge NOWY/ZMIENIONY. Auto-odświeżenie na `focus` okna
  (zmiany z Eksploratora). Przetwarzanie ręczne — baner tylko informuje i podpowiada.
  Długości przewodów: slot `wires` uznaje też kolumnę „Lenght” w liście połączeń
  (`_conn_xlsx_has_lengths` → `via_conn` w statusie); osobny plik „Właściwości
  przewodu” potrzebny tylko gdy kolumna pusta/nieobecna — `import_wire_lengths_xlsx`.
  Globalny status KB: `GET /api/zuken/kb/status-all` (`get_kb_sync_overview`, lekki skan bez PDF),
  front `refreshKbAlerts`/`renderKbAlerts`: kropka `ps-status-dot` przy wyborze projektu +
  baner `kb-alert-banner` nad widokami (Przetwórz teraz / Baza wiedzy / Później — ukrycie do
  zmiany stanu, sessionStorage `ru_kb_alert_dismissed`). Odświeżany przy loadUserPS, focus, kbRefreshStatus.
  Pliki główne projektu: `main_schematic` / `main_e3s` w `zuken_controller_settings` (nazwa pliku);
  `_apply_active_schematic` (wybór aktywnego schematu: wskazany albo najnowsza rewizja),
  `resolve_main_e3s` (wskazany → ta sama nazwa co aktywny PDF → jedyny → najnowszy),
  `kb_move_file` (przeniesienie do `Dokumentacje urzadzen`, czyści wskazania), `open_main_file`.
  Pliki z podfolderu `Dokumentacje urzadzen` nie zajmują slotów pdf/e3s/ctrl.
  Lista usterek egzemplarza (widok `unit-list`, pozycja w Codzienne + kafelek
  w Panelu projektu): przegląd egzemplarzy bieżącego projektu (`renderUnitOverview`,
  filtr ?ps=) → szczegół listy. Tabela `defect_units` (wiele-do-wielu usterka↔
  egzemplarz: record_id, unit_code np. `PS011871-236`, solution_id wybrany
  wariant, scope 'unit'|'range', range_from/to dla usterek seryjnych,
  repaired_units JSON {kod: data} napraw per egzemplarz w serii, note,
  repaired_at); usterka bez wpisu nie pojawia się na liście; reworki
  produkcyjne zostają w dotychczasowym rejestrze. Ta sama usterka może być
  na liście 2× z różnymi wariantami (dedupe w endpointach, nie UNIQUE).
  Usterka seryjna (badge SERIA a–b) pojawia się automatycznie na listach
  egzemplarzy z zakresu w obrębie jednego PS (`_unit_in_range`).
  Endpointy: `GET/POST /api/unit-lists/<code>/entries` (quick-add tworzy rekord+wpis),
  `POST .../link` (podepnij istniejącą / scope=range; `carry_from=<id>` przy
  konwersji unit->range przenosi wariant/notatkę/repaired_at → repaired_units,
  bo klient potem kasuje stary wpis — bez carry_from dane wpisu giną),
  `PATCH/DELETE /api/unit-entries/<id>` (note, repaired_at, solution_id,
  unit_repair, range_from/to — zmiana zakresu czyści repaired_units spoza niego),
  `GET /api/unit-lists` i `.../export` (CSV UTF-8-BOM `;`, kolumny Wariant/Seria).
  Powrót do miejsca źródła: `STATE.returnTo` + `popReturn()`/`goBack()`
  (otwarcie usterki z listy `unitOpenDefect` → po zapisie/edycji wraca na listę).
  Druk: `unitPrint` buduje `#print-unit-list` i woła `pywebview.api.print_ui`
  (desktop_web → CoreWebView2.ShowPrintUI przez BeginInvoke; window.print() w
  WebView2 jest no-op) z fallbackiem `window.print()` w przeglądarce.
  Menu: 3 sekcje (Codzienne/Projekt/Ustawienia). Widok `project-hub` = Panel projektu
  (kafelki: Pliki KB → `openKbManager`, Dokumenty, Spis, Kontrola, Reworki + status
  z `KB_ALERT.data`, `renderProjectHub`); podwidoki projektu bez własnych pozycji
  w menu — `PROJECT_VIEWS` trzyma `nav-project-hub` aktywnym. Baner KB tylko otwiera
  modal (`kbAlertProcess`), przetwarzanie wyłącznie przyciskiem w modalu.
  Tabele funkcji paneli dotykowych Acetech (DOCX, np. `Funkcje_paneli_*_tabela.docx`):
  `parse_acetech_panel_docx` (rozpoznanie po nagłówku „Wyjście Acetech”, zipfile+XML),
  `_ps_panel_functions` + `_panel_function_matches` dokładają `panel_functions`/`panel_file`
  do `controller_logic` w odpowiedzi asystenta — warstwa „klawisz panelu → wyjścia O.x +
  warunek działania”, niezależna od wyboru pliku logiki. UI: wiersze plików
  `kbFileRow` (Główny / Użyj jako logiki / Do dokumentacji / Otwórz), przyciski Zuken/Schemat w
  panelu bocznym (`ps-quick-open`, endpoint `/api/zuken/kb/<ps>/open-main`).
  FK w SQLite są wyłączone — kasowanie dzieci jest jawne.
- `backups/` — paczki backupu (~1.3 GB, gitignored)
- `python-embed/` — przenośny WinPython (~303 MB, gitignored, per maszyna)
- `sumatrapdfcache/`, `SumatraPDF*` — podgląd PDF (gitignored)
- `webview_profile/` — trwały profil WebView2 (`private_mode=False` w `desktop_web.py`);
  trzyma localStorage UI: `ru_last_ps` (domyślny projekt PS stanowiska — fallback),
  `ru_last_ps_<username>` (ostatni projekt per użytkownik), `ru_theme`,
  `ru_active_user`, `ru_zuken_nav` (historia zapytań asystenta per projekt:
  `{byPs:{"<PS>":[{q,mode},...]}}`, klucz "" = tryb „Wszystkie schematy",
  po 30 wpisów na projekt; przełączenie projektu w oknie asystenta ładuje
  jego historię — `zukenNavRestore`), stan paneli (gitignored)
- `config.json` — jest w repo, ale **bez sekretów** (hasło SMTP przeniesione do
  `secrets.json`, gitignored). Stare hasło zostaje w historii git → rotacja w Gmailu.
- `secrets.json` — sekrety lokalne (SMTP), nadpisuje klucze config.json (gitignored)
- `build/` — artefakty builda release (gitignored); `migrations/` — SQL-e systemowe **w repo**
- `venv/` — venv z Nuitką do buildów (gitignored); `node_modules/` — narzędzia minifikacji

## Workflow (Adam, 2 komputery, bez OneDrive)

- **Kod** — git/GitHub: repo `Adam-Lukasik/rejestr_usterek`, aktywny branch
  `develop` (linia główna rozwoju; `main` = wydania, scalane przy release).
  Przed pracą `git pull`, po `commit` + `push`.
- **Cały katalog** (z db, Bazą wiedzy, backupami) — Adam przenosi na pendrive
  między pracą a domem: na docelowym kompie zmienia nazwę starego katalogu na
  `..._old`, kopiuje całość z pendrive. Rutyna, nie optymalizować bez pytania.
  Uwaga: program zmienia mtime `rejestr_usterek.db` przy KAŻDYM starcie, więc
  kopiowanie na istniejący katalog z opcją „Zastąp wszystkie starsze” (Total
  Commander) potrafi pominąć nowszą treściowo bazę (incydent 29.09: 88 vs 87
  usterek). Kopiując na istniejący katalog — „Zastąp wszystkie”.
- **Pendrive D:** `D:\rejestrusterek` to gotowa instalacja testowa w układzie
  paczki (`app/`, `data/`, `Updater.exe`). Ręczna aktualizacja: mirror
  `build/release/RejestrUsterek/app` → `D:\rejestrusterek\app` (bez ruszania
  `data`), kopia `Updater.exe`, baza najlepiej przez SQLite backup do
  `data/rejestr_usterek.db`, Baza wiedzy robocopy `/E` do `data/Baza wiedzy`.
  Archiwum paczek: `D:\aktualizacja_X.Y.Z` (zip + latest.json). W Git Bash
  robocopy wymaga `MSYS2_ARG_CONV_EXCL='*'`, inaczej `/MIR` zamienia się w ścieżkę.

- Komunikaty commitów po polsku, krótko, konwencja jak w `git log`.
- Konwersacje Devina NIE migrują między maszynami — ten plik jest pamięcią
  długoterminową; aktualizować przy zmianach workflow/struktury.

## Konwencje kodu

- **NIGDY `> nul` / `2> nul` w bashu (Git Bash).** Tworzy realny plik `nul` w
  katalogu projektu (zarezerwowana nazwa Windows) i psuje rozszerzenie „Python
  Environments” (`glob expansion failed ... os error 1` → komunikat „Default
  interpreter path could not be resolved”, incydent 7.12). W bashu używać
  `/dev/null`, w PowerShellu `$null`; `>nul` wolno tylko w plikach `.bat`.
  Usunięcie: `[System.IO.File]::Delete('\\?\C:\...\nul')` w PowerShellu.

- Backend: Flask, proste funkcje `api_*`, odpowiedzi `jsonify`, komunikaty przez
  `smsg()` (i18n). DB przez `sqlite3` + `Row`.
- Frontend: vanilla JS w jednym HTML-u, `t()` dla i18n, `escapeHtml()`,
  helpery typu `wireLabelAttrs()` współdzielone między widokami.
- Aktualny projekt PS: `STATE.lastSelectedPS` = jedyne źródło prawdy; zapis tylko
  przez `setCurrentPS()` (synchronizuje wszystkie selektory: `global-ps-select` w
  sidebarze, `f-projekt`, `docs-ps-select`, `reworks-ps-select`,
  `zuken-summ-ps-select`, `zuken-context-project-select` + przeładowuje aktywny
  widok). Klucz localStorage z `psStorageKey()` (per user). Po ustaleniu
  użytkownika wołać `loadUserPS()` (login/sesja/quick-switch). Wyjątki: „Wszystkie
  schematy" w asystencie i otwarcie z rekordu usterki NIE ruszają globalu;
  `f-projekt` chroniony gdy `STATE.editingRecordId`.
- Powiązane usterki w asystencie: backend (`diagnose_defect`) oznacza `scope`
  (0=ten projekt, 1=ten sam klient, 2=reszta), sortuje, zwraca `history_context`;
  klient z `_resolve_client_for_ps` (param > lists.projekty > zuken_ps_summaries
  > zuken_projects), porównanie `_clients_match`/`_client_key`.
- Moduły sterownika w asystencie: złącze modułu rozpoznaje
  `_CIRCUIT_CTRL_CONN_KEYWORDS` (m.in. ACETECH, CARNATION, EVPSS, CODE 3,
  SWITCH NODE) po funkcji BOM — koniec dostaje rolę 'source'. Zasilanie
  samego modułu NIE idzie przez złącza wyjść (gruby przewód, osobne oczko
  -RT przy module): `module_supply` w `_trace_circuit_impl` — kandydaci -RT
  w lokalizacji złącza ze zgodną funkcją → BFS grafem przez elementy
  przechodnie → zacisk bezpiecznika z `_ps_fuse_rails` terms/slots
  (fallback po zgodności `circuits` bezpiecznika, match='circuits').
  UI: karta końca pokazuje 'Zasilanie modułu: F13 30A · RT14 —[118]→ RT36'.
- Strzałki kierunku przepływu (E3): na referencjach pozaarkuszowych
  (`/19.E7`) stoją wektorowe trójkąty 5.7×11.3/11.3×5.7 pt; wierzchołek NA
  aparat = jego zasilanie/wejście, OD aparatu = wyjście zasilające sieć.
  Ekstrakcja `_page_arrow_entries` (trójkąt w osi etykiety pinu `n/N`,
  pitch ~11.3, etykieta aparatu przy pinie 1) → cache `zuken_pdf_arrowdir`
  (wersjonowany `ver`, unieważniany po mtime; DROP+CREATE przy zmianie
  algorytmu), leniwo przez `_pdf_schematic_arrowdirs` + precompute w
  `process_ps_knowledge_base` (~6 s/60 stron, prefiltr stron po raw_text).
  W trace: `arrow` na końcach + strzałka 'in' unieważnia rolę 'source'
  ze słów kluczowych (moduł jest wtedy współodbiornikiem na swoim
  zasilaniu). Walidowane: X4 PS012056 — 12/12 pinów 'out', lampy 'in'.
- Bezpieczniki w asystencie: `trace_circuit` rozwiązuje element -F przez
  `holder_code` (dokładny kod → sufiks tylko jednoznaczny lub bez prefiksu —
  sufiks w obcej lokalizacji brał cudzy obwód: F12 pokazywał =CAB+MIK-FH12),
  potem parowanie -F→-FH/-U z geometrii etykiet PDF (`_ps_fuse_rails` →
  `holders`/`slots`; oprawki przewodowe innego numeru niż element:
  F20→=CAB+TWR-FH1, F19→FH15, F18→FH36, F6@Walia→=CAB+BSI-FH15), na końcu
  sloty -U z `rt_to_u`. Uwaga: `devs_by_clean` ma wpis per pin — dedupe przed
  testem jednoznaczności. Walia: elementy `-F<n>_BOX` siedzą w skrzynce
  `=BOX+ACT-A10` — gniazdo to jej piny `nA`/`nB` (`box_pins`); część
  elementów jest w raporcie z prądem w nazwie (`-F8_3A`, `rated`); oprawka
  nieobecna w raporcie jest dla niego przezroczysta — końce jej przewodów
  to etykiety `-RT` nad/pod kolumną bezpiecznika (`terms`: F1→RT122+RT12,
  F24→RT150+RT145). Zwora/mostek pinów między sąsiednimi -F (uchwyt
  2-stanowiskowy -U147 dla F9:1=F11:1, szyna wyjściowa F10:2=F41:2):
  na stronie bez własnego terminala, w szerszym zasięgu kolumny
  (|dx|<=80), terminal zajęty przez inny -F na TEJ SAMEJ stronie =
  terminal wspólnej szyny — `bars` zapisuje parę dla OBU bezpieczników
  i terminal dokładany jest do `terms`. `bars` bierzemy tylko ze strony
  `terms` — strony-zestawienia mają rozjeżdżające się etykiety i dawały
  złudne pary (F13 łapało cudzy RT1 na str. 56). Numery pinów na tych
  planszach: etykieta terminala POD symbolem -F = pin 1, NAD = pin 2
  (pin zwory narzucany stroną geometrii — F9/F11 zwora na pinie 1,
  F10/F41 na pinie 2). Seed-terminali nie rysujemy jako osobnych
  obciążeń — `trace_circuit` scala je w syntetyczny węzeł -F z pinami
  1/2 (stub-hop `F9:1→RT167:1` + oryginalna ścieżka); pin 1 = terminal
  z końcem roli 'terminal' (stud zasilania), samotny terminal bez
  takiego końca = pin 2. Terminal zwory: tor pin→terminal prowadzony
  przez syntetyczny węzeł `=<lok>-ZW<a>_<b>` (hop `internal='busbar'`
  na segmencie zwora→terminal) + odnoga do sąsiedniego bezpiecznika
  (end role 'fuse', klik → jego obwód). Frontend: węzeł `ZW*`
  (`/^ZW/`) rysowany poziomym prostokątem jak splice-okrąg
  (`nd._bar`), krawędź 'busbar' = przerywana linia + etykieta
  `js.zuken.busbar`. Ponadto pass wektorowy w `_ps_fuse_rails` wykrywa
  szyny NARYsowane w PDF (wszystkie ogniwa mają własne terminale —
  mechanizm brakującego terminala ich nie widzi): `_pdf_page_line_segments`
  (operatory m/l/re) + `_merge_runs_h/_v` (najpierw klaster po y/x —
  sekwencyjny merge wchłaniał biegi obcych współrzędnych) → kandydat to
  poziomy bieg ściśle wewnątrz obrysu skrzynki (obrys = DOMINUJĄCA para
  (top,bot) wśród ścianek ogniw — deduplikowane; medianę zaburzają
  scalone przewody pinowe), przecinający ≥1 ściankę w środku zasięgu x,
  z końcówką pinową ≥2 ogniw; krawędź skrzynki odpada testem
  "końce ścianek > przejścia" (ścianki KOŃCZĄ się na krawędzi, przechodzą
  przez szynę). Ogniwo bez -F z ciągłym pionem = przelotka (FH0) —
  jej etykiety -RT nad/pod dokładane do węzła (`taps`). Podzbiory
  członków z dwóch krawędzi prostokąta scalane w nadzbiór. Wykryte u
  Walii: MOR F9:1↔F11:1 i F10:2↔F41:2 (uchwyty -U147/-U146 = BOM
  'AK 602 010 002 2 WAY BUS-BAR'), szyna BSI F1:2..F4:2 + przelotka FH0
  (zworka MTA 0301226 docinana — brak w BOM jako urządzenie), =BOX
  F33:2..F36:2 (-U210 = '4 WAY BUS-BAR'). Etykieta -U najbliższa szynie
  i obecna w mapie BUS-BAR z BOM trafia do `bars[*]['holder']` → hop
  `bar_holder` → węzeł ZW rysowany jako klikalna oprawka (ent-link na
  clean urządzenia); bez holdera — etykieta `ZW…`. `pitch` rozstawu
  ogniw liczony z samych etykiet -F (`-FH`/`startswith('-F')` łapie też
  -FH!). Bezpiecznik bez toru → karta "rozpoznano, brak
  okablowania" (`js.zuken.circuitNoWires`) — trwałe missy u Walii to
  F5 (125A MEGA, brak etykiety na schemacie i urządzenia w raporcie) i
  A11 (=CAB+MOR-A11 "Comms Fuse Box" — obudowa skrzynki bez reprezentacji;
  jej bezpieczniki F9–F11/F41 śledzone przez terminale RT). Sloty
  jednopinowe (-U z pinem '' w raporcie, E3 scala oba zaciski w jeden
  węzeł — banki Mega/MIDI jak F6–F10@PS011871): `u_split` w
  `_ps_fuse_rails` rozbija pin '' na kołki '1'/'2' geometrią — strona
  rysunku banku = strona z największą liczbą członków grupy
  (strony-zestawienia powielają rząd), szyna = najszerszy poziomy bieg
  przez ≥2 kolumny ≤100 pt od rzędu -F, terminale -RT w kolumnie
  |dx|≤90 sortowane względem mediany fy etykiet (POD etykietą = pin 1,
  NAD = pin 2). `_circuit_extend_adjacency` przenosi raportowe krawędzie
  na kołki i okablowuje grupę: szyna -SZYNA↔kołek `rail_pin`, element
  -F między kołkami. Ręczna łatka `connection` do kołka strony szyny
  (RT3:1↔U9:2 = ta sama szpilka co RT111). Jednopinowy element -F
  dostaje w `trace_circuit` post-pass rozdzielający końce na piny
  '1'/'2' wg kołka slotu pierwszego przeskoku 'fuse' (inaczej diagram
  rysuje jedną grupę ~11 odnóg zamiast dwóch stron jak przy F49).
  Krawędzie u_split (szyna↔kołek, kołek↔element, element↔kołek) niosą
  meta `_rail_*` jak model elem↔szyna; `_rail_violation` w
  `trace_circuit` po wejściu na szynę przepuszcza tylko fizyczne
  odczepy (kołki/terminale) i element zasilający `feed` — przejście
  PRZEZ element innego członka = obcy obwód (gdy `feed` pusty —
  każdy element). Członkowie szyny dostają syntetyczne końce roli
  'fuse' (odnogi klikalne w ich obwody, jak `sibs` przy zworach);
  frontend na węźle SZYNA przycina odnogę do przeskoku ZA kołkiem
  -U (pokazuje przewód/zacisk albo element, `e._beyond` dopisuje
  '→ SZYNAx/SPx' gdy tor dociera do kolejnego węzła zbiorczego).
  Banki narysowane bez etykiet -F (np. =CAB na str. 1 sch.2
  PS011871 — sloty U3–U7 = F11–F15, fabryczne bezpieczniki MAN,
  dolna szyna = akumulator pojazdu bazowego): pass w
  `_ps_fuse_rails_raw` kotwiczy bank łańcuchem >=3 etykiet -RT w
  sąsiednich kolumnach, gdzie każda jest terminalem innego
  jednopinowego slotu -U; etykieta łańcucha = pin '1' (wyjście),
  pozostałe scalone terminale = pin '2' (szyna, np. odczep RT71
  na U4). Członków dokłada tylko do DOKŁADNIE JEDNEJ przeciętej
  grupy (rzędy na stronach-zestawieniach objęłyby kilka banków),
  zero przecięć → nowa grupa (D10|RAIL|SZYNA3 = F11–F15). Diagram:
  `circuitFuseDownPin` musi łapać też DRUGI pin roli 'feed' — oprawki/sloty
  (FH/FR/F/U i zespół -A10) mają oba piny 'feed' (np. FH1:1 zasilanie,
  FH1:2 → przewód 405 → X295 → A15); bez tego rysowała się tylko strona
  wejściowa. Dla pinu-'feed' downEnd = ends[0] (uporządkowane wg
  istotności), dla 'other' — preferencja role 'load'.
- Szyny wykryte wektorowo (`bars` z `_ps_fuse_rails`) materializują się
  w grafie ZAWSZE w `_circuit_extend_adjacency` jako węzeł-hub ZW z
  krawędziami 'busbar' do wszystkich odczepów — nie tylko przy zapytaniu
  o bezpiecznik-członek (wcześniej tor np. F22 uciekał przez cudzy F3 do
  ładowarki, bo miedziana szyna +BSI nie istnieje w raporcie połączeń;
  poprawny tor: G1→RT6→przewód 245→RT8→ZW→RT128→FH22/F22). Węzeł ZW jest
  przelotowy w trace jak SZYNA. Konsekwencje w `trace_circuit`:
  wycofywanie pętli w ścieżkach końców (podwójna reprezentacja szyny —
  graf + synteza query-time — dawała cykle ZW→RT→ZW; pętla jest wycinana
  zamiast przerywać ścieżkę), deduplikacja identycznych końców przed
  cięciem sel[:12] (zduplikowane końce terminali wypychały np. FR10),
  degradacja par nieprzechodzących przez zapytane urządzenie
  (`_touches_seed` — główny tor F22 musi iść przez F22, nie przez obce
  ogniwo szyny), elementy -F z parowania `terms` traktowane jak elementy
  szeregowe (`_series_li`) — pary supply↔supply przez własne piny są
  legalne (F3: bateria→szyna→F3→ładowarka). Przeskoki syntezy query-time
  ZW→pin rodzeństwa niosą `internal='busbar'` (bez tego walidator
  zgłaszał EDGE-UNSUPPORTED). PS012056 = seria na schematach PS012055
  (w KB nie ma 055 — ten sam projekt, inny numer serii). Testy:
  `test_circuit_invariants.py` (0 ERROR) + `test_circuit_main_path.py`.
- Zestawienie bezpieczników (`get_ps_fuses`) ma własne parowanie geometrią
  (`_pdf_geometry_candidates` + głosowanie między arkuszami + tekstowe
  `_pdf_holder_candidates`). `_resolve_dev_label` przy remisie kandydatów
  wybiera urządzenie okablowane w TYM projekcie (`conn_devs`) — `known_devs`
  łączy BOM-y wszystkich projektów i alfabetycznie wygrywał cudzy kod
  (=CAB+BSI-FH15 z Walii zamiast =CAB+TWR-FH15 z EoE → holder_real bez
  przewodów).
- Oprawki -FH vs osadzony bezpiecznik: `rating` wiersza oprawki w
  `zuken_ps_fuses` to KATALOGOWY limit gniazda sparsowany z opisu
  ('up to 30A' w 'FUSE HOLDER ... 12/24VDC'), NIE prąd bezpiecznika.
  Adam chce widzieć tylko faktyczny element: `_fuse_holder_fuses()`
  daje mapę oprawka→-F (odwrotność `rails['holders']` + dokładny
  holder_code istniejący w adj) i `ratings` clean→prąd. `trace_circuit`
  post-procesem podmienia `internal_label` krawędzi 'fuse' na 'F19 20A',
  dokłada `ld['fuse_label']` (frontend: etykieta scalonego pinu +
  nagłówki karty/diagramu), tytuł zapytania o oprawkę to 'FH15 → F19 20A
  (obwody)' i tnie 'up to xA' z opisów oprawek (`_strip_holder_rating_text`
  na ld/e.function, e.desc, hop.to_function, conn_meta). W `get_ps_fuses`
  wiersz oprawki scala się z wierszem jej bezpiecznika NIEZALEŻNIE od
  prądu (stary warunek 'różny rating = osobny bezpiecznik' był błędny —
  rating oprawki to limit), więc FH15/FH1 wsiąkają w F19/F20: wiersz
  bezpiecznika dostaje holder_article + obwody oprawki gdy miał tylko
  generyczne 'Obwód instalacji'. Niesparowane oprawki zostają jako
  `is_holder` (+ew. `fuse_in` z odwrotności holder_real) — frontend
  rysuje chip 'gniazdo bezpiecznika' zamiast badge'a prądu/typu; opisy
  oprawek i holder_description też czyszczone. Kody -FR NIE są oprawkami
  bezpieczników: w BOM projektów to końcówki tulejkowe/fastony
  (wire-end ferrule); `_CIRCUIT_FUSE_RE`/`_FUSE_HOLDER_RE` obejmują
  tylko F/FH/U. Pary FR24/FR25 bywają szpilkami przełącznika spoza
  raportu i wymagają łatki `device_link` (np. S300/S106), ale sama
  końcówka nie jest topikiem.
- Pozycje bezpieczników w skrzynkach NIEWIDOCZNE w raporcie połączeń
  (boxy COMMS IGN/PERM na str. 42 PS011871 — raport agreguje wyjścia do
  -SP31/-SP32): `_pdf_page_text_positions` (tokeny z XY: etykiety + prądy
  'xA' + frazy CAPS jak 'COMMS IGN' — cache `zuken_pdf_textpos`, format
  {'v':2,'items':...}, zapis toleruje lock) + `_pdf_fuse_boxes` (pasmo
  prądów w jednym y → split po przerwie x>40 na osobne boxy; tylko
  standardowe prądy z `_STD_AMPS`; >=3 pozycje; out_dev = najbliższa
  etykieta -X/-RT/-SP w kolumnie poniżej, ale NIE -FH/-FR/-U/-F — to
  oprawki albo końcówki/modelowane elementy, nie wyjścia boxa).
  `_populate_ps_box_fuses` (w generate_...):
  `zuken_ps_box_fuses` z nazwą boxa z opisów przy wyjściach (out_desc
  'COMMS IGN'/'COMMS PERM', fallback sygnał; suffiks -N przy kolizji).
  Komórka = litera NAD kolumną + cyfra POD nią (końce gniazda siatki
  A-F×1-6 → 'A1'..'F6'); dopasowanie POZYCYJNE i-ty znak→i-ta kolumna
  (okno odległości pudłuje); przypisanie kolumna→etykieta wyjścia jest
  GLOBALNE `_min_cost_pairs` (sąsiednia etykieta bywa bliższa: prąd
  przesunięty w lewo symbolu — bez tego poz.2 łapała -X202 zamiast
  -X203); feed/out w pionie ≤160, etykiety '-X414#1' łapane z '#'.
  Wiersze w get_ps_fuses: `is_box_fuse`, clean 'COMMS IGN A1', wires z
  out_dev (sufiks-match w conn_devs), circuits = sygnał wyjścia.
  `trace_circuit` rozwiązuje 'COMMS IGN A1'/'COMMS IGN 1' → seed
  out_dev (X206), label 'COMMS IGN A1 5A → KL 15 COMMS'. Frontend: chip
  'bezpiecznik w skrzynce' + klik→obwód. Diagnostyka pokrycia:
  `tools/inventory_fuses.py [PS]`. Sortowanie zestawienia: klik w
  nagłówki (sortZukenFuses, cykl asc→desc→domyślne, prąd numerycznie).
- Bieguny akumulatorów: raport E3 nie wiąże oczka -RT ze szpilką baterii
  (wiersz z pustym kodem urządzenia, pin '{4}'/'{5}') — końcówka wygląda
  na wiszącą (D02). `_ps_battery_studs` odtwarza połączenie z geometrii
  schematu: para znaków '+/−' w stałym rozstawie poziomym (8..100 pt,
  EoE ~56, Walia ~14) na stronie z symbolem `-G<n>`; etykieta -G
  przypisywana 1:1 `_min_cost_pairs` (bateria KFZ bez etykiety
  „pożyczała" -G3 sąsiada); bateria bez -G → syntetyczny kod
  `=SYS+LOC-AKU<n>` z tokenów POD biegunami (nad nimi leżą etykiety
  przewodów/końcówek — stąd filtr y<=my+30). -RT do najbliższej pary
  (≤230 pt), biegun '−' gdy obwód GND/PE/MASA, inaczej '+'; tylko oczka
  wiszące albo masowe. `_circuit_extend_adjacency` dokłada krawędź
  `_internal='battery'` (+`_batt_pin`) do węzła (bateria,'+'/'−');
  `_circuit_end_role` → 'gnd' dla '−', 'source' dla '+'. Tokeny
  `_pdf_page_text_positions` (format v4: etykiety `-[A-Z]{1,3}\d+`
  łapią też -A/-Q itd., `/` w słowach CAPS) łapią też `-G\d+`, `=SYS`,
  `+LOC` i znaki '+/−'. Audyt D02 pomija te końcówki (`_bats` w
  schema_audit, wspólny `_wadj` z `_rails`).
- Nazwane szpilki aparatów: `_ps_device_studs` — ten sam mechanizm co
  baterie, dla nagłówków kolumn POSITIVE/NEGATIVE/PE-EARTH/EARTH/GROUND/
  NEUTRAL nad zaciskami aparatu (inwerter -A9 na EoE: RT59→POSITIVE,
  RT60→NEGATIVE, RT63→PE/EARTH). -RT przypisywany do kolumny nagłówka
  (|dx|<=45, pionowo <=220), przy remisie kolumn rozstrzyga
  biegunowość obwodu; urządzenie = najbliższa etykieta
  `-(A|S|Q|M|B|H|P|N|T)<n>` w promieniu 350 pt od nagłówka, kod z BOM
  przez prefiks-score. Krawędź `_internal='stud'`, tylko oczka wiszące.
- Łatki `device_link`/`power_rail` mogą wskazywać urządzenia spoza
  raportu (np. -F6..-F10 z banku bezpieczników): `_patch_dev` ma
  fallback na BOM projektu (pełny kod verbatim albo jednoznaczny
  clean), a brakujące węzły pinów są tworzone — szyna/wiązanie wewn.
  działa też dla urządzeń bez wierszy w `zuken_connections`
  (RT3 na wspólnej szynie F6–F10: power_rail z members RT3:1 +
  F6..F10:1).
- Tłumaczenia tekstów schematu (sygnały/funkcje/arkusze/kolory): tabela
  `zuken_translations` (forma→pl/en/de, kind=phrase/token/jargon,
  source=core/local) — display-time `_localize_payload` dokłada pola `*_t`
  do odpowiedzi API (wrappery nad `*_impl` na końcu zuken_service.py;
  whitelist `_LOCALIZE_KEYS`, bez `description`/`signal`; `conn_meta` bez
  `desc`/`label`). `translate_term`: fraza→n-gram→tokeny; kody z cyframi
  i żargon wprost; ALL-CAPS zachowane; miss → `zuken_term_unknown`
  (lokalna kolejka „Do tłumaczenia" w Słownikach, edycja admin:
  `/api/zuken/terms`). Seed: `tools/author_terms_seed.py` →
  `data/terms_seed.json` → `tools/seed_terms.py`; eksport przez
  `SYSTEM_TABLES` + `DELETE_WHERE`/`TABLE_ROW_OVERRIDES` w
  export_migrations (wpisy `local` przetrwają update). Frontend: `tr()`,
  `origTitle()`. Wyszukiwanie po tłumaczonych nazwach: `_query_token_groups`
  podstawia tokeny zapytania pokrywające pełne tłumaczenie wpisu
  wielowyrazowego formą oryginalną (precyzyjne grupy per-token);
  klika `_term_token_expand` NIE jest już używana do grup — łączyła
  wszystkie tokeny wpisu w chmurę synonimów i zatruwała dopasowanie
  (GND expandowało do 265 tokenów, "siren cancel" trafiało w
  rejestrator/telematykę). Gdy forma wpisu jest w innym języku niż
  sygnały projektu i precyzyjne grupy nic nie trafiają, `_match_signals`
  odpala wariant zapasowy `groups.loose` (jedna grupa scalona per wpis).
  Warianty GND sygnału degradowane w rankingu, gdy zapytanie nie
  zawiera gnd/masa/earth (`_CIRCUIT_GND_TOKENS`). `explain_device_code` dla `de` tłumaczy
  `desc_en` słownikiem (glossary nie ma desc_de).
- Nowe typy bazy wiedzy: tablica `KB_TYPES` w HTML + obsługa w backendzie.
- Ścieżki plików KB: zawsze przez `zuken_service.resolve_kb_filepath(..., heal_db=True)`
  — naprawia ścieżki po przeniesieniu katalogu projektu.
- Prace nad obwodami/przewodami: sygnały mają `wire_number`, `signal`,
  `signal_name`, `wire_color`, `cross_section`, `length` — używać
  `wireLabelAttrs()` do etykiet.

- Rysunki złączy (widok od strony przewodów): `connFaceLayout()` rozpoznaje rodzinę
  po artykule/opisie z `zuken_ps_connectors`/BOM, `connFacePinAt()` numeruje gniazda,
  `connFaceSvg()` rysuje. Rodziny: JPT, MCP (AMP 2.8 3-rzędowe), MINIFIT,
  MICROFIT, MOLEXSR (Micro-Fit 1-rzędowy), SUPERSEAL, MATENLOK, TE2P (MQS/MCON
  2p), CIRC7 (okrągłe 7p, komórki kołowe) — **dwie numeracje tej samej
  geometrii**, rozróżniane flagą `L.was`: TE 1718230-x (X388/X396 =
  wtyczka do oryginalnej wiązki auta bazowego) wg rys. TE: środek=1,
  pierścień 2-7; wkładka lampy Waś "03 złącze waś" (artykuł `WAS IV.1`,
  X268/X395 — złącze przy samej lampie, nie mylić z X388!): pierścień
  1-6 od góry za ruchem wskazówek, środek=7 — tłoczone numery na zdjęciu
  gniazda lampy (funkcje E3 zgodne: 1=GND, 2=pozycja, 3=cofania,
  4=kierunek, 5=stop, 6=mgła, 7=pozycja2); wypustka pozycjonująca na
  obwodzie między pinami 4 a 5 — trapezowe wcięcie, rysowane TYLKO dla
  `L.was` (dla tej rodziny wyłączona generyczna belka zatrzasku — to
  złącze bagnetowe), DF11 (Hirose 2-rzęd.),
  FASTIN/FF250 — dwie serie: stara 1809xx (2-kolumnowe pionowe, rys. C-163007)
  i nowsza "housing lance" 1721xx/17189x/171433 (poziome 2×n/2: 4p=172134,
  6p=171898+171897, 8p=172135/172136, 10p=172137/172138; 2p=172129/172130
  pionowo 2×1) — `L.lance`, zatrzask na górnej ściance, wbudowana numeracja
  `unverified`; moduł centralki WAECO ML-22/44 ma DWIE wtyczki numerowane
  wspólnie 1-10 (6p: dół 1,2,3 / góra 6,7,8; 4p: dół 4,5 / góra 9,10) —
  pokryte rekordami USER `171898-1` (X158/X86, zweryfikowane z instrukcji)
  i `172134-1` (X87, mapowanie pinów `unverified`); dokumenty w
  `Baza wiedzy/PS012732/TE_*`,
  MIC (TE AMP Multi-Interlock 171892-1, 9p: siatka 2×5, góra 1-5, dół
  6,7,zatrzask,8,9 — środek dolnego rzędu to zatrzask, nie pin; X346/X347/
  X390-X393 = moduły Carnation),
  ROW (ogólny 1-rząd, `unverified`), USER (ręczny pinout, `/api/zuken/conn-pinouts`).
  USER: `pins_map` to lista row-major lub obiekt `{"map": [...], "devices":
  {"QC13": {"1": "4"}}, "unverified": true, "latchSide": "left"}` — `devices`
  wiąże rysunek
  OBUDOWY z urządzeniem, gdy jego artykuł to goły terminal (np. QC12/QC13/QC14
  = terminale MCP/MQS we wtyku `RBA2` Body Controllera Sprintera VS30, BCM V2
  A907 900 08 06: siatka 2×18, MCP 1-8 + odstęp + MQS 9-34); `devmap` tłumaczy pin urządzenia na
  etykietę komory, `'x'` w map = komórka poza wkładką (odstęp, nie rysowana);
  `latchSide` `"left"`/`"right"` = zatrzask na bocznej ściance obudowy, wypustka
  przy dolnym rzędzie zamiast belki u góry/dołu (np. Carling VCH-01 = X133,
  wtyk przełącznika Contura — numery wzdłuż ścianek, zatrzask przy pinie 3).
  Nowe rodziny dodawać tylko ze zweryfikowaną numeracją (rysunek katalogowy/zdjęcie
  od Adama); niepewny kierunek → `unverified: true` (ostrzeżenie w oknie złącza).
  Typ bez rysunku: węzeł i tak klikalny — okno pokazuje przewody i pinout.
  Kolory przewodów: `connFaceSvg(L, pin, {wireColors})` — mapa pin→[[baza,prążek]]
  z `wireColorPair(wire_color)`; 1 przewód = baza+prążek po skosie, 2 = podział po
  przekątnej, 3+ = pasy; wybrany pin = gruba niebieska obwódka. Mapę buduje
  `colorsFor()` w `showConnFace` (zestawienie + hopy obwodu) i w
  `showReworkConnFace` (item.pins); mini w diagramie dostaje kolor z `nd.edge`.
  Wariant obrysu: `CONN_LEVER_ARTS` = artykuły z blokadą dźwigniową
  (VAG 4H0 906 231 / osłona 1-968321-2, X168): dźwignia po prawej stronie
  korpusu, wypusty prowadnic i narożne, a dla siatki 4×10 — kwadratowy rastr
  z pasem szczelin między bankami pinów i numerami rzędów na marginesach.
- Diagram obwodu (`circuitSvgForLoad`): węzeł-pin aparatu-seeda na styku toru
  zasilania i masy (ostatni węzeł `trunk` + pierwszy `gndChain`, ten sam `dev`,
  brak krawędzi wewnętrznej) **scalany w JEDEN węzeł** złącza (`nd.pins`,
  `nd._absWire` = krawędź wchłoniętego pinu masy dla koloru w mini) — osobne
  pudełka pinów czytały się jak "dwie połówki" wtyczki (X388 = jedna wtyczka
  w lampę Waś). Ograniczone do złączy (`/^x/i` clean lub znany `connFaceLayout`)
  — pary wtyk/gniazdo (X300/X300' = inny `dev` + krawędź 'mate') i topiki
  (krawędź 'fuse' na pinach oprawki) zostają osobnymi węzłami w ramce seeda.
  `rowOf` dostaje alias `dev:pin` → indeks scalonego węzła dla wszystkich
  `nd.pins`. Piktogramy typu urządzenia: `DEV_KINDS`/`devKind()` (regex na
  info+desc+module_label → lamp/fan/motor/speaker/horn/lock/pump/heater/
  solenoid/antenna/module), `devGlyph()` rysuje symbol schematowy po LEWEJ
  stronie węzła (seed + role load/source), `DEV_KIND_EMOJI` w etykietach odnóg.
  Podgląd SVG bez UI: wyciągnąć funkcje z HTML-a w node i zrzut przez headless Edge.

- Klikalność w asystencie: `entLink(q, label)` (jawny link) i `entText(raw)` (escape +
  kody aparatów znane w PS → linki; zbiór z `/api/zuken/known-devices`). Jeden handler
  `click` w fazie capture na `[data-ent-q]` → `goZukenEntity(q)` (nowe zapytanie,
  zamyka okna złącza/ścieżki). Historia ◀ ▶ + ścieżka: `ZUKEN_STATE.nav`,
  `zukenNavPush/zukenNavGo`. Ctrl+klik na węźle diagramu = od razu obwód.
- Listy kategorii: `zuken_service.assistant_list()` → `/api/zuken/assist-list`
  (bezpieczniki z prądem „7,5A”, przekaźniki, gniazda — „gniazdo 12V”,
  „gniazdo usb”, „zapalniczka”, „gniazdo NAK”); karta `assistListCardHtml()`.
- Aliasy firmowe: tabela `zuken_query_aliases` + wbudowane `_ASSIST_BUILTIN_ALIASES`
  (NAK → EJECT/SHORELINE/+NAK itd.); edycja w widoku Słowników, API
  `/api/zuken/aliases` (GET/POST/DELETE). „;” w terminach = osobne wymagane
  grupy (`SOCKET;12V` = tylko gniazda 12V). Grupy tokenów z aliasami:
  `_query_token_groups()` używane w `trace_circuit` i `assistant_list`.
- Test UI bez klikania: headless Edge + CDP (node 22 ma globalny WebSocket),
  `openAiDiagnosisModal({projekt, default_query})`, zrzut `Page.captureScreenshot`.

## Granica pojazdu bazowego w torach zasilania (Mercedes Sprinter 2×AKU)

- Sprinter w wersji z dwoma akumulatorami ma FABRYCZNIE: oba akumulatory
  (CHASS i AUX), skrzynkę rozdzielczą na plusie AUX z bezpiecznikami 150A MIDI
  oraz przewód minus-AUX→masa. Zabudowa NIE dokłada własnego akumulatora,
  tylko dołącza się oczkami -RT do fabrycznych punktów — dlatego tych
  elementów nie ma w BOM ani w raporcie połączeń (PS012056: G3 zero przewodów,
  brak AUX GND, bezpieczniki 150A tylko jako oprawki FH2-FH14 "1 pos: Midi").
- Sygnatury w danych: przewody oczko→oczko urywające się na granicy zabudowy
  (50 "CHASS" RT9↔RT10 — nazwa myląca, funkcje BOM obu zacisków to "AUX
  Battery"; RT10 to zacisk bezpiecznikowy MIDIVAL M5 na plusie AUX);
  lokalizacja =HLT+FSI (RT22, K9) to strefa fabrycznej skrzynki.
- IMPLEMENTACJA (13.12.2026): `base_vehicle_iface()` w zuken_service —
  klasyfikator końcówek granicy pojazdu bazowego: 'battery' (funkcja BOM
  "AUX/CHASS Battery"), 'factory_fuse' (artykuł MIDIVAL/fuse terminal),
  'factory_feed' (funkcja/sygnał zaczyna się od AUX/CHASS + przekrój ≥16 mm²;
  uwaga: dotyczy CAŁEGO przewodu, więc oba końce pary oczko-oczko są ciszone,
  także strona zabudowy jak RT12 inwertera — decyzja Adama: to nie szum,
  ale akceptowalne, bo montaż oczywisty). D02 w audycie je wyklucza
  (wymagało cross_section w ctx.connections); trace_circuit dokłada
  `base_vehicle` do końców -RT, UI badge 🚐 (js.zuken.baseVehicle.*).
  Znane braki: "AUX - Main switch" (przewody 271/272 przy fabryczno-
  zabudowym S2) też łapie się w factory_feed — zamortyzowane tym, że
  fuse rails i tak wykluczają te zaciski.

## Kontrola schematów — świeżość skanu

- `run_scan` zapisuje meta skanu w `app_state` klucz `audit_scan:<PS>` (JSON
  {at, version, stages}); `list_issues` zwraca `scan`/`scan_stale`/`app_version`
  — stale gdy brak skanu, inna wersja programu albo skan starszy niż 30 dni.
- UI Kontroli pokazuje wtedy baner `audit-stale-banner` z przyciskiem skanu
  (zgłoszenia z detektorów NIE zamykają się same przy zmianie kodu detektora —
  zamykają się dopiero przy kolejnym skanie; stąd incydent 11.12: zgłoszenia
  D02 z 25.11 wisiały jako "Nowe" mimo poprawionych wykluczeń bezpiecznikowych).

## Kontrola schematów (schema_audit.py)

Rejestr błędów/braków w danych Zuken + łatki-nakładki dla asystenta + eksport
listy poprawek dla inżyniera E3. Nowy widok „Kontrola schematów"
(`data-view="schema-audit"`), API pod `/api/zuken/audit/*`.

- **Rejestr**: `zuken_issues` (lokalna, NIE tabela systemowa) —
  `fingerprint` = `D<nn>|<klucz>` stabilny między skanami (dedupe/upsert).
  `target` = 'engineer' (do E3) | 'internal' (do uzupełnienia u nas);
  statusy i ważność w `CATEGORIES`/`OPEN_STATUSES`. Komunikaty PL/EN/DE jako
  `msg_key`+`msg_params` w `AUDIT_MSG`, render przez `amsg()`/`render_issue()`
  (nie trzymać gotowych tekstów w bazie). Lokalizacja = `location` JSON
  (schematic_id/page/bbox/grid → `device_location()`, `grid_ref()` siatka
  ramki '2.B'); wycinek PNG `snapshot_png()` (pypdfium2 + PIL, oba w
  SELF_CHECK_MODULES).
- **Skan**: `run_scan(ps, stages)`; DETECTORS D01–D15, etap 'data' (tylko
  baza — leci też w `_audit_autoscan` po generate summaries/import) i 'pdf'
  (geometria schematu — tylko przycisk Skanuj). Nieodtworzone zgłoszenia
  zamykane: internal→'done', engineer→'verified' gdy zmieniła się rewizja
  (`ps_revision_key` = max(imported_at)+mtime schematu). Regresja
  (verified/done → zgłoszenie wróciło) otwiera jako 'new'.
- **D02 dangling_terminal**: końcówka -RT z jednym przewodem PE/GND to
  poprawny punkt masowy w nadwoziu (oczko przykręcane do karoserii) —
  pomijana przez `_is_pe_gnd_wire` (kolor GNYE/YE-GN albo słowo
  PE/GND/GROUND/EARTH/MASSE/MASA w sygnale/funkcji; `wire_color` jest w
  `Ctx.connections` właśnie dla tego).
- **D10 busbar_unmodeled**: pass wektorowy wykrywa prostokąt szyny czysto
  geometrycznie — bez weryfikacji raportu zgłaszałby też zwory zamodelowane
  elektrycznie. `_bar_report_connected` tłumi zgłoszenie gdy: (A) uchwyt -U
  zwory ma wiersze w raporcie (porównanie full albo clean — holder bywa bez
  prefiksu lokalizacji jak '-U210') albo (B) członkowie osiągalni raportowo
  w ≤4 przeskokach (multi-source BFS po `Ctx.neighbours`, trafienie INNEGO
  członka = połączeni). W BOM zwora bywa osadzona mimo braku zamodelowania
  (część kupowana, rysowana grafiką — Walia miksuje stary/nowy styl) —
  wtedy `bom_article`/`bom_desc` w params i zdanie `busbar_unmodeled.bom`
  w opisie przez preprocessing `render_issue` (klucz `{bom}` w desc,
  zawsze ustawiany — inaczej format pada na starych zgłoszeniach).
- **D14 pinout_missing**: `_conn_face_family()` to PORT predykatu
  `connFaceLayout()` z frontendu (rodziny złączy) — przy dodawaniu rodziny
  w JS trzeba zaktualizować tutaj, inaczej fałszywe 'missing'. Grupuje po
  artykuł+opis jak raport rysunków (`get_ps_connector_types`: artykuł z BOM
  halves ma pierwszeństwo); missing→warn, unverified→info; suggestion
  kind 'pinout' → frontend otwiera `openConnPinoutEditor`.
- **D15 pdf_report_label**: etykiety z `zuken_pdf_symbols` nieznane raportowi
  ani BOM. `symbol_clean` trzyma segment +lokalizacji (+BL1-X186) — zawsze
  przez `zs.clean_device_code` przed porównaniem. Pomija RT/SP/W/U/FH/FR/ZW,
  numery przewodów kolorowych (OG193A, P13RD), AWG*, i dopisuje `near`
  (ten sam rdzeń litera+cyfry albo prefiks ≥4 znaki).
- **Łatki**: `zuken_data_patches` (TABELA SYSTEMOWA — w migracjach,
  `uid` UUID stabilny między bazami; eksport nie polega na id). Rodzaje
  (`PATCH_KINDS`, walidacja w `_clean_patch_payload`):
  'connection' (szpilka/pin → `_wire_adjacency(with_patches)`, hop `patched`),
  'fuse_holder' (-F→-FH → `holders`), 'busbar' (members fuse:pin:term →
  syntetyczny `bars` z węzłem -ZW/sibs, hop 'busbar' z 🩹), 'box_fuse'
  (box_name+cell → nakładka READ-TIME w `get_ps_fuses`, NIE do
  `_populate_ps_box_fuses` — ta regeneruje tabelę przy imporcie),
  'device_location' (device→full_code =SYS+LOC-… → alias przy rozwiązywaniu
  zapytania w `_trace_circuit_impl`), 'device_link' (device + pin_a/pin_b →
  wewnętrzna krawędź `_internal='switch'` w `_circuit_extend_adjacency` —
  przejście przez aparat spoza raportu: hebel/stycznik/blok, np. A359
  ML-RBS A↔B; rysunek ⏻, `js.zuken.viaSwitch`), 'power_rail' (members
  dev:pin ≥2 → pełna siatka krawędzi `_internal='busbar'` między zaciskami
  wspólnej szyny śrubowej — Carnation: RT123+RT132 / RT133+…; członkowie
  nie-RT dostają pass przez `internal_devs`). Uwaga: tor przechodzi przez
  aparat dopiero po `device_link` — same łatki 'connection' do jego pinów
  kończą ścieżkę (BFS staje na urządzeniu nie-'pass'). Szynę można
  przybliżyć samymi 'connection' między -RT (RT są przechodnie), ale bez
  węzła szyny w diagramie. `_diagnose_defect_impl` czyta SUROWE
  `zuken_connections` — łatki nie wchodzą do grupowania obwodów w
  diagnozie (znany limit). `_ps_fuse_rails` to WRAPPER:
  `_ps_fuse_rails_raw` (geometria, cache) + nakładki łatek — wykrywacze
  wołają `_ps_fuse_rails_raw` (surowe!). `_mark_redundant_patches` przy
  skanie sprawdza wszystkie rodzaje (connection: wiersz w raporcie;
  fuse_holder/busbar: urządzenia połączone w surowym grafie; box_fuse:
  wiersz w `zuken_ps_box_fuses`; device_location: BOM ma już pełny kod).
  apply_suggestion obsługuje kind translation/alias/patch; kind 'pinout'/
  'photos'/'text' nie mają apply — UI pokazuje własny przycisk. Zakładka
  Łatki ma formularz ręcznego dodania (admin, `auditPatchNew`).
- **Role i flaga dewelopera**: role to `admin`/`technik`/`podglad` (bez
  zmian — wszystkie checki `role=='admin'` nietknięte). `users.is_dev` =
  flaga nad rolą admina: dev dostaje osobne menu „Deweloper"
  (`data-view="developer"`, nav gated przez `_isDev()`) z narzędziami
  destrukcyjnymi (dziś: Skan od zera, selfcheck). Nadanie: `DEV_USERS`
  w config.json (bootstrap przy init_db, po username) albo checkbox w
  edycji użytkownika — tylko dev widzi pole i może zapisać (403 inaczej);
  dev nie może zdjąć flagi sam z siebie. Backend: `_is_dev(u)`, kom.
  `devRequired`; scan z `reset:true` wymaga deva.
- **Dev-reset**: `reset_issues(ps, detectors=None)` usuwa auto-zgłoszenia
  PS (detector IS NOT NULL, wraz z `rejected`/fingerprintami) + ich pliki;
  ręczne zgłoszenia i łatki zostają. `run_scan`/`start_scan` z `reset=True`
  → skan „jak pierwszy raz". Z UI: menu „Deweloper" (is_dev) → „Skan od
  zera". Z API: `POST /api/zuken/audit/scan` z `{"reset": true}` (dev).
  Z terminala: `python -c "import schema_audit;
  print(schema_audit.reset_issues('PS011871'))"`.
- **Observe**: `POST /api/zuken/audit/observe` (zalogowany) → D14a:
  `connFaceLayout()==null` i brak USER pinoutu → `report_pinout_missing`
  (fingerprint `D14|OBS|<art>`, raz na sesję per artykuł, pusty ps pomija).
- **Eksport**: `export_batch` → `DATA_DIR/exports/audit/<PS>_<stamp>_<bid>/`:
  XLSX (własny writer sharedStrings — openpyxl NIE jest zależnością),
  PNG wycinki, szkic .eml (X-Unsent:1). Status→'sent', `zuken_issue_batches`.
- Admin = `_audit_admin()`; wykrywacze liczą zawsze na SUROWYCH danych
  (bez łatek) — łatki to osobna warstwa naprawcza.
- Testy na KOPII bazy: `RU_DATA_DIR` na katalog z kopią db (uwaga: `/tmp`
  w Git Bash ≠ `C:\tmp` — WinPython widzi `C:\tmp`, Git Bash AppData\Temp).

## Test chmurowy Azure (grudzień 2026, gałąź feature/postgres)

- Cel: serwer centralny w chmurze (trial 30 dni), klienci desktop sync SQL;
  **Baza wiedzy (pliki) NIGDY nie trafia do chmury** — zostaje lokalnie/nas.
- **WDROŻONE 11.12 jako serverless** (VM odpadła: trial ma zerowe kwoty na wszystkie
  rodziny VM, auto-increase odrzucany): Azure Container Apps `rejestr` + PostgreSQL
  Flexible Server `pg-rejestr` (B1ms, PG15, polandcentral) + Azure Files `appdata`
  (katalog /app/data) + ACR `acrrejestradam`. RG `rg-rejestr-test`. URL:
  `https://rejestr.mangodesert-967081d4.polandcentral.azurecontainerapps.io`
  (TLS automatyczny, bez Caddy'ego). Runbook: `docker/azure/README_AZURE.md`.
- **Aktualizacja serwera**: `powershell -File tools\azure_deploy.ps1` (build paczki
  → az acr build zdalny → containerapp update; bump VERSION w app.py przed). Upload ZIP
  przez /api/server-update NIE działa trwale (efemeryczny FS kontenera).
- Dwie zapory KB: klient `"SYNC": {"KB_ENABLED": false}` (config/secrets —
  `_kb_sync_enabled()`: `/api/sync/run` pomija KB, `/api/kb-sync` zwraca status
  'disabled'; tryb SMB nieobjęty) + serwer env `RU_KB_HUB_DISABLED=1` (`/api/kb/hub/*` → 403).
- Seed zrobiony 11.12: `migrate_sqlite_to_pg.py --reset` z kopii sqlite backup API
  (129 rekordów, weryfikacja OK); firewall PG: reguła `adam-dom` (IP domu) +
  `allowazureservices` (0.0.0.0 = ruch azure). Tabele pochodne Zuken poza sync —
  "zamrożone" z seeda; re-seed wg README po pełnym syncu klientów.
- az CLI: zainstalowane, ale NIE na PATH w istniejących procesach — wywołanie:
  `& "C:\Program Files\Microsoft SDKs\Azure\CLI2\python.exe" -IBm azure.cli ...`
  (PowerShell; przez az.cmd w bashu psuje quoting). Logowanie: tenant
  6fa71205-ca1b-4766-abc7-a13dd1282b21, subskrypcja a32815de-4856-4543-b2bd-362a3791ffbb.
  Uwaga: `az acr build` streamując logi potrafi paść na cp1250 (UnicodeEncodeError) —
  build w chmurze i tak dobiega końca, sprawdzać tagi w ACR zamiast logów klienta.
- Sekrety (hasło PG/klucze) w %TEMP%\pg-admin-pw.txt itp. — do przeniesienia w bezpieczne miejsce.

## Serwer centralny (Docker)

- `server_main.py` — headless entrypoint (bez webview/tkinter), env `RU_HOST`/`RU_PORT`/`RU_DATA_DIR`.
- `docker/` — Dockerfile (python:3.12-slim), docker-compose.yml (port 5050, wolumen `./data`),
  requirements-server.txt (bez pywebview), config.docker.json (HOST 0.0.0.0), INSTRUKCJA_DLA_IT.txt.
- `python tools/build_server_pack.py` → `build/server/rejestr_usterek_serwer_v<VERSION>.zip`
  (plaski układ dla Dockerfile, ~360 KB; VERSION brany regexem z app.py).
- Docker Desktop CLI: jest w PATH użytkownika (dodał instalator), ale sesje/procesy
  uruchomione PRZED instalacją go nie widzą — fallback:
  `C:\Users\adamj\AppData\Local\Programs\DockerDesktop\resources\bin`.
  Lokalne testy: kontenery `rejestr-usterek` (wolumen `build/server/rejestr_usterek_serwer`
  → `/app`, port 127.0.0.1:5050, PG przez `rejestr-usterek-db` postgres:15) — rebuild paczki
  (`build_server_pack.py`, NIGDY nie rusza `data/`) + `docker restart rejestr-usterek`
  KONFLIKT PORTU: kontener trzyma 127.0.0.1:5050 — aplikacja desktopowa też używa 5050,
  więc przy testach desktopu przeglądarka/webview trafia do kontenera (stary kod, ścieżki
  /app/data). Przed testami desktopu: `docker stop rejestr-usterek` (startuje z Dockerem).
  wystarczy do przetestowania nowej wersji serwera.
- Klienci: przeglądarka `http://serwer:5050` lub portable exe z `"server_url"` w
  `desktop_config.json` — wtedy klient jest thin-clientem (bez lokalnej bazy).

## PostgreSQL (dual-backend, gałąź feature/postgres)

- Silnik: `RU_DB_ENGINE` (sqlite domyślnie | postgres) albo `DB_ENGINE` w config.json;
  adres `RU_DATABASE_URL` / `DATABASE_URL` (secrets.json). Notebook/standalone = SQLite jak dotąd,
  serwer = PostgreSQL. Sterownik (`psycopg`, `psycopg-pool`) tylko w `requirements-server.txt`
  (import leniwy — exe/Nuitka bez PG działa).
- `db_layer.py` — jedyny punkt połączeń z bazą główną (`db_layer.connect`; używają `app.get_db_connection`,
  `zuken_service.get_db`, `backup_service._main_conn`). Pliki SQLite kopii/paczek zawsze przez
  `db_layer.connect_sqlite`. Dla PG wrapper emuluje API sqlite3 (execute/cursor/fetch*/Row z dostępem po nazwie
  bez wielkości liter/lastrowid/rowcount) i **tłumaczy SQL**: `?`->`%s`, `INSERT OR REPLACE/IGNORE`->ON CONFLICT
  (cel = klucz główny z katalogu), `datetime('now')`, `GLOB`, `json_extract`, `IFNULL`/`INSTR`, `LIKE`->`ILIKE`,
  `COLLATE NOCASE` (kolacja ICU `nocase` tworzona przy starcie puli), `PRAGMA` (emulacja `table_info`, reszta no-op),
  DDL (AUTOINCREMENT->IDENTITY, BLOB->BYTEA, REAL->DOUBLE PRECISION, INTEGER->BIGINT, usuwanie FOREIGN KEY —
  FK w SQLite są wyłączone i kasowanie dzieci jest jawne), cytowanie 6 kolumn camelCase w `records`
  (`MIXED_CASE_COLUMNS`), `RETURNING id` dla `lastrowid`. Parametry int/float/bool są wysyłane jako
  „unknown” (jak afinicja SQLite: int do kolumny TEXT działa). Błędy psycopg mapowane na
  `sqlite3.OperationalError/IntegrityError` (kod łapie je jak dotąd). SAVEPOINT tylko dla zapisów/DDL
  (`RU_PG_SAVEPOINTS=all` także dla SELECT, `0` = wyłączone). `RU_DB_DEBUG=1` drukuje każdy błąd SQL
  (także połknięty przez try/except).
  Parametry typu `str` są czyszczone z bajtów NUL (`\x00`) przy execute/executemany
  (PG odrzuca NUL w text, a ekstrakty PDF/DOCX/MSG potrafią je zawierać; bytea nietknięte).
- **Zasady pisania SQL (obie bazy):** kolumny po aliasie wyłącznie w podzapytaniu (PG nie pozwala
  `ORDER BY (alias >= 1)`), `SELECT DISTINCT` + `ORDER BY` wyrażenie spoza listy -> podzapytanie,
  `ON CONFLICT ... SET count = tabela.count + 1` (nie samo `count`), zawsze `ORDER BY` z unikalnym
  rozstrzygnięciem remisów (`, id`) tam, gdzie liczy się „pierwszy wygrywa” (rewizje projektów mają
  zduplikowane dane); bez `rowid`, `sqlite_master`, parametrów nazwanych `:x`; wielkie literały jako typy
  niezmienne (czasy jako TEXT ISO).
- Backup/restore PG: `pg_dump`/`pg_restore` (format custom, pliki `.pgdump`; narzędzia z `RU_PG_BIN`, PATH
  lub `pgdev/pgsql/bin`); paczki ZIP mają `manifest.engine`. **Scalanie baz (`merge_database`, sync) działa
  tylko SQLite<->SQLite** — w PG zwraca `merge_pg_not_supported` do czasu synchronizacji przyrostowej przez API.
- Dev lokalnie (bez Dockera): **systemowy PostgreSQL 19** (usługa `postgresql-x64-19`, auto-start
  z Windows) na porcie **5433**, auth `trust` dla localhost (bez hasła), klient
  `C:\Program Files\PostgreSQL\19\bin\psql.exe`. Baza testowa `rejestr_tktest` (`--locale=C`, UTF8).
  Baza PG powinna mieć kolację `C` (porządek jak BINARY w SQLite).
  Historia: PG17 odinstalowany 11.12.2026 (kopia danych w `C:\Users\adamj\pg17_backup_przed_usunieciem`);
  przenośne `pgdev/pgsql` wycofane (można skasować — zawierało tylko testowe bazy).
  Test PG: `RU_DB_ENGINE=postgres RU_DATABASE_URL=postgresql://postgres@127.0.0.1:5433/rejestr_tktest
  python-embed/WPy64-312101/python/python.exe test_tickets.py` (bazę wcześniej zdropować i utworzyć na czysto).
- Narzędzia: `tools/migrate_sqlite_to_pg.py --src <db> --dst <url> --reset` (COPY + korekty typów + weryfikacja
  + ANALYZE), `tools/diff_engines.py --pg <url>` (te same żądania HTTP + scenariusz zapisów na SQLite vs PG,
  raport różnic i czasów, błędy SQL), `tools/load_test.py` (równoległe klienty HTTP).
  Znane różnice: remisy w niedeterministycznych zapytaniach (inna wybrana rewizja przy zduplikowanych
  danych, kolejność wierszy przy równych kluczach) — raportowane jako DIFF/ORDER w różnicówce.
  Migracja NIE kopiuje `sync_ctl`/`sync_log` (są lokalne dla instancji; skopiowanie `instance_id` psuje sync,
  a triggery PG dopisują log już podczas COPY) — serwer zachowuje własny `instance_id` i na końcu seeduje log.
  Weryfikacja długości kolumn TEXT liczy po stronie Pythona jak migrator (UTF-8 replace + bez NUL), bo surowe
  `LENGTH()` SQLite potrafi dawać fałszywe różnice na niepoprawnych bajtach UTF-8.
- Docker PG: `docker/docker-compose.pg.yml` (postgres:15 + aplikacja, `POSTGRES_PASSWORD` w `.env`; generować
  alfanumeryczne, bo trafia do URL). Lokalny pilot Windows/Docker Desktop: `docker-compose.pg.local.yml`
  (w paczce serwerowej) — app tylko `127.0.0.1:5050`, PG tylko `127.0.0.1:55432` (na notebooku 5432/5433
  bywają zajęte), dane PG w nazwanym wolumenie `pgdata` zamiast bind-mountu Windows. Komenda z katalogu
  paczki: `docker compose -f docker-compose.pg.yml -f docker-compose.pg.local.yml up -d --build`.
  Sprawdzone 10.12.2026: build, migracja realnej bazy, `/api/selfcheck`, auto-backup `.pgdump` czytelny
  przez `pg_restore --list`, sync w obu kierunkach. Docker CLI po instalacji per-user bywa poza PATH:
  `%LOCALAPPDATA%\\Programs\\DockerDesktop\\resources\\bin\\docker.exe`. `docker exec` ze ścieżkami `/app/...`
  w Git Bash wymaga `MSYS2_ARG_CONV_EXCL='*'`. Obraz `python:3.12-slim` instaluje obecnie pg_client 17;
  z serwerem PG 15 dump/restore-list działa (nowszy pg_dump obsługuje starszy serwer).

## Synchronizacja przyrostowa (sync_service.py, niezależna od silnika)

- Model hub-and-spoke: serwer (SQLite albo PG) = hub, notebooki (SQLite) = klienci. Zastępuje ręczną paczkę ZIP
  (`/api/sync/export|import`, tylko SQLite<->SQLite — zostaje jako awaryjna).
- `install()` (z `init_db`): tabele `sync_log` (seq, tbl, key, op, ts, origin) i `sync_ctl` (ctx, instance_id, seeded,
  kursory `push:<url>`/`pull:<url>`, last_run), wyzwalacze AFTER INSERT/UPDATE/DELETE na tabelach z `SPECS`
  (SQLite: 3 triggery/tabela; PG: funkcja plpgsql + trigger), `defect_units.uid` (UUID, klucz synchronizacji —
  lokalne `id` jest całkowite i NIE wędruje) + `updated_at`, seed logu istniejącymi wierszami.
  Przed migracją bazy notebooka do nowego huba trzeba najpierw uruchomić `install()` na SQLite — `uid` powstaje
  raz u klienta i jest kopiowany; inaczej klient i hub wygenerują różne klucze dla tych samych wpisów.
  `sync_ctl.ctx`: '' = zapis lokalny (origin ''), '-' = wyciszone (klient stosuje pobrane zmiany — brak echa),
  `<instance_id>` = serwer stosuje push klienta (logowane z origin klienta, więc inni klienci pobiorą, a źródło nie).
- Strategie (SPECS): `lww` (records, solutions, defect_units: nowszy updated_at/created wygrywa; usunięcie wygrywa
  z nieświeższą edycją; `repaired_units` serii scalane kluczami), `blob` (photos, documents, solution_photos,
  solution_documents: niezmienne po UUID, dane pobierane tylko gdy brak — `nodata` + `/api/sync/fetch`),
  `overwrite` (zuken_glossary, zuken_controller_settings: kolejność nadejścia), `union` (lists['lists'], rekurencyjnie),
  `users` (tylko dopisywanie, nigdy hasła; konflikt nazwy = pominięty).
  **Poza zakresem v1:** zuken_reworks(+zdjęcia), zuken_data_patches/issues, pliki Bazy wiedzy (`/api/kb-sync`), tabele
  pochodne Zuken, usuwanie użytkowników/elementów list.
- Endpointy (admin): `GET /api/sync/info|changes`, `POST /api/sync/push|fetch|run`. `POST /api/sync/run` bierze konfigurację
  `SYNC: {URL, USER, PASSWORD}` z secrets.json (przycisk „Synchronizuj dane z serwerem” w ustawieniach kopii).
  Kolejność: push lokalnych zmian (seq > push-cursor), potem pull (seq > pull-cursor − `SEQ_OVERLAP`, bo commit w PG
  może być poza kolejnością seq; apply jest idempotentny). Kursory w `sync_ctl` per adres peera. Wynik `pulled`
  może przy każdej synchronizacji wynosić do `SEQ_OVERLAP` (20) nawet bez nowych danych — liczy ponownie pobrane
  pozycje z overlapu; oznaką braku pracy jest `pushed=0` i brak zmian w `report`.
- Znaczniki czasu LWW pochodzą z zegarów maszyn (czas lokalny ISO) — NTP wymagane; PG ma `SET TIME ZONE Europe/Warsaw`
  (`RU_PG_TZ`). Zapisy lokalne w `defect_units` MUSZĄ ustawiać `updated_at` i `uid`, a kasowanie wołać `_mark_deleted`
  (tombstone z czasem usunięcia). Po sklonowaniu bazy na inną maszynę: `python tools/sync_cli.py reset-identity`.
- Narzędzia/testy: `tools/sync_cli.py` (init/api/sync/state/status/reset-identity), `python test_sync.py sqlite|postgres`
  (prawdziwy hub HTTP + klienci A/B: tworzenie, konflikt edycji, usunięcie z dziećmi, scalanie napraw serii, idempotencja).

## Synchronizacja Bazy Wiedzy przez API (kb_sync_service.py)

- Osobny mechanizm od sync SQL — pliki KB (PDF/XLSX/DOCX, ~1 GB) nie wędrują przez `sync_log`, tylko jako
  całe pliki po HTTP. Trzystronny plan: stan bazowy (poprzedni zsynchronizowany hash, `DATA_DIR/.kb_server_sync_state.json`)
  ↔ lokalna `Baza wiedzy` ↔ serwer. Klasyfikacja per plik (sha256): upload / download / delete-remote /
  delete-local / skip. Usuwanie NIGDY nie kasuje plików — przenosi do `DATA_DIR/.kb_removed/<batch>/` po obu stronach.
  Konflikt (zmiana po obu stronach od baseline albo edycja vs usunięcie) = zgłoszony w `conflicts`, nic nie jest
  nadpisywane — rozwiązuje użytkownik. Pliki techniczne (`Thumbs.db`, `desktop.ini`, `.DS_Store`, `~$*`) pomijane.
- Endpointy serwera (admin): `GET /api/kb/hub/manifest` (lista rel-path + sha256 + size), `GET|PUT|DELETE
  /api/kb/hub/file?path=<rel>` (download/upload/usuwanie do `.kb_removed`), `POST /api/kb/hub/process` +
  `GET /api/kb/hub/process/status` (tło: przetwarzanie/indeksowanie zmienionych projektów PS + `Komponenty`,
  stan `_KB_PROC_STATE` z wynikami per projekt). Upload przez PUT zabezpieczony `safe_rel_path` (brak `..`
  i ścieżek absolutnych); zapisy atomowe przez plik tymczasowy.
- Klient: `POST /api/kb-sync` — jeśli `SYNC.URL` w secrets.json, idzie przez API hub-and-spoke
  (`kb_sync_service.sync_with_server`, login admina z `SYNC.USER`/`PASSWORD`); bez SYNC.URL stary tryb SMB
  (`kb_manifest.json` na udziale) — zostaje jako fallback. Po synchronizacji serwer sam indeksuje projekty
  dotknięte uploadem/usunięciami; klient indeksuje lokalnie tylko to, co pobrał (`pulled_ps`/`pulled_components`).
  Wynik w polu `hub` odpowiedzi; UI: przycisk „Synchronizuj Bazę Wiedzy” w ustawieniach kopii obok sync danych.
- Autoryzacja klienta do serwera sync (od grudnia 2026): hasło NIE jest trzymane w secrets.json.
  `_server_sync_auth(data, user)` w app.py rozwiązuje dostęp w kolejności: login/hasło z żądania (modal)
  → SYNC.USER/PASSWORD z config/secrets (opcjonalne) → hasło przechwycone przy logowaniu do aplikacji
  (`_LOGIN_PW_CACHE`, wyłącznie pamięć procesu) → zapamiętany token serwera w `DATA_DIR/.server_sync_auth.json`
  (gitignored; token 30-dniowy jak w przeglądarce — zmiana hasła go NIE unieważnia, bo aplikacja nie kasuje
  tokenów przy zmianie hasła). Brak danych → 401 `serverAuthRequired`, złe hasło → 401 `serverAuthInvalid`;
  frontend wtedy otwiera modal `modal-server-auth` (adres serwera w localStorage `ru_sync_url`) i ponawia
  synchronizację z podanymi danymi. Uwaga: hasła użytkowników NIE synchronizują się między instancjami
  (strategia users = tylko dopisywanie) — konto musi istnieć na serwerze; po pierwszym zalogowaniu token
  przejmuje obsługę, więc rozjazd haseł przestaje mieć znaczenie do wygaśnięcia/odwołania tokena.
- Indeksowanie KB na PG — znalezione w pilocie różnice silników (naprawione): podzapytanie w `FROM (...)`
  MUSI mieć alias (SQLite nie wymaga); porównanie `file_mtime IS ?` nie działa z parametrem — obecnie
  `COALESCE(file_mtime,-1) = ?` z wartownikiem `-1` dla braku mtime (spójne z INSERT, który zapisuje surowe NULL).
  SELECT bez savepointa po nieudanym zapytaniu zatruwa transakcję PG do końca połączenia — pierwotny błąd SQL
  ginie pod komunikatem „current transaction is aborted”; diagnostyka: `RU_DB_DEBUG=1` w env kontenera
  (`docker exec -e RU_DB_DEBUG=1 ...`) wypisuje pierwsze failing SQL.
- Serwer wymaga `fonttools` (w `docker/requirements-server.txt`) — bez niego pypdf spamuje warningami
  i gorzej ekstrahuje tekst z części fontów; lokalny WinPython ma go zawsze, obraz Dockera nie miał.

## System Zgłoszeń (tickety ECR/ECN/zadanie/usterka produkcyjna, v4.0)

- **Tylko serwer centralny** (`RU_SERVER=1`): endpointy `/api/tickets*` i
  `/api/departments*` zwracają 403 na standalone, frontend ukrywa sekcję menu.
  Tabele ticketów świadomie POZA sync_service (hub-only, nie replikują się).
- **Backend**: `tickets_service.py` (logika, numeracja per typ+rok w app_state,
  workflow z TRANSITIONS, audit w ticket_events), `notify_service.py` (Teams,
  kolejka+wątek+retry, płaski JSON pod Power Automate). Endpointy w app.py.
- **Frontend**: osobny `tickets.js` (odstępstwo od jednoplikowej konwencji —
  jak translations.js; serwowany przez `/tickets.js`, w minify.js/build_release/
  build_server_pack). Widoki: kanban (drag&drop z walidacją can.move_to,
  auto-refresh 15 s), kalendarz miesiąc/tydzień, lista z eksportem CSV,
  administracja. Routing `#ticket=<id>` (deep linki z powiadomień).
- **Uprawnienia — rozdzielenie administracji** (bariera organizacyjna,
  nie twarda granica): rola (admin/technik/podglad/operator) ≠ flaga
  `is_ticket_admin` ≠ `is_manager`+department. Admin rejestru NIE kasuje
  ticketów bez flagi; ticket admin NIE zarządza kontami rejestru (ma tylko
  PATCH pól zgłoszeniowych użytkowników i POST kont operatorów — rola
  wymuszona). Bootstrap: admin rejestru nadaje pierwszą flagę w edycji konta.
- **Rola `operator`**: dostęp tylko do zgłoszeń; `_operator_guard`
  (before_request, whitelist) zwraca 403 dla API rejestru. Frontend: operator
  widzi wyłącznie sekcję Zgłoszenia, ląduje na kanban/liście, polling
  rejestru pomijany.
- **Użytkownicy**: nowe kolumny users — department, is_manager, teams_webhook,
  is_ticket_admin (migracja w init tickets_service). create/update_user
  przyjmują te pola; panel admina rejestru ma sekcję Systemu Zgłoszeń.
- **Powiadomienia Teams**: webhook per osoba (users.teams_webhook) i dział
  (departments.webhook_url + notify_new). Zdarzenia: ticket_assigned,
  ticket_new_in_dept, tickets_overdue_digest (raz dziennie po 7:00,
  app_state.tickets_digest_last), webhook_test. Deep linki wymagają
  publicznego URL — app_state `tickets_public_url` (UI w zakładce Działy).
  Instrukcja flow: `docs/teams_powiadomienia.md`.
- **Integracja z rejestrem**: przycisk „Utwórz zgłoszenie" w detalu usterki
  (prefill: typ usterka_prod, tytuł klient+model+kategoria, opis, PS,
  record_id); powiązane tickety w detalu usterki (record_id); link zwrotny
  w tickecie otwiera usterkę.
- **Testy**: `python-embed\WPy64-312101\python\python.exe test_tickets.py`
  (startuje server_main.py na tymczasowym katalogu; mock-webhook HTTP
  rejestruje payloady). CDP UI: dev_server_5099 + tools/cdp_ui_check.js.
  Uwaga: dev_server_5099 NIE woła init_db — na świeżym RU_DATA_DIR zainicjować
  raz przez `python -c "from app import init_db; init_db()"`.
- **Pułapka Windows**: kill tylko przez taskkill/PID albo kill_shell —
  dwa procesy potrafią się podpiąć pod ten sam port 5099 (SO_REUSEADDR)
  i serwować STARY kod mimo restartu (objaw: /api/version stare).

## Weryfikacja

- `node check_i18n.js` — kompletność tłumaczeń
- `python test_multilang.py` — testy wielojęzyczności
- Brak formalnego test runnera; testować ręcznie przez UI.

## Diagram obwodu głównego — specyfikacja (ustalona z Adamem)

Tor główny (`cp.main_path`, `circuitSvgForLoad` z `srcEnd`/`contPath`) rysujemy
jako schemat ideowy BEZ ramek wokół symboli (skrzynki zostają tylko dla złączy
wielopinowych):
- **Bezpiecznik** (`withFuses`): topik jak w E3 + `F17 250A MEGA` (prąd i typ z
  `zuken_ps_fuses.fuse_type`) + opis funkcji z sąsiednich RT (np. AUX GŁÓWNY
  BEZPIECZNIK) tylko przy symbolu; piny oprawki U8:1/U8:2 przy końcówkach.
- **Akumulator** (`withBatt`): para koniec + terminal RT w jednym symbolu
  płytek, biegun + zwrócony do obwodu, zacisk przy swojej płytce.
- **Przekaźnik** (`withRelays`): styk (piny 14/12 lub 30/87) + cewka 86/85
  obok połączona linią przerywaną; dioda/rezystor/⏱ tylko gdy BOM je zna
  (`relay_coils[*].suppression/timed`); klik w cewkę przewija do `#coil-*`.
- **Zaciski RT/U** na torze: małe kółko + nazwa; opisy zawierające
  bezpiecznik/fuse/Sicherung nie są powtarzane przy RT.
- **Etykieta przewodu**: tylko numer, kolor, przekrój, długość (bez nazw
  sygnałów E3 — idą do tooltipu); przewód z zapytania wyróżniony tłem.
- **Zapytany element**: półprzezroczyste podświetlenie tła, nie ramka.
- Pasek postępu: `zukenLoadingHtml` (+ placeholder `#zuken-circuit-loading`).

## Asystent obwodów: historia napraw na obwodzie (grudzień 2026)

- `_defect_device_index` (zuken_service) indeksuje symbole urządzeń
  (`_DEFECT_DEV_RE`: X/F/FH/FR/RT/SP/K/M + numer) z element/typ/opisProblem
  rekordów + tytułów/opisów wariantów — liczone na żywo przy zapytaniu
  (rejestr ~150 wpisów, koszt znikomy, brak tabeli cache).
- `_circuit_defect_history` w `trace_circuit` dopasowuje usterki po przecięciu
  z urządzeniami obwodu; tier: 0=złącze zapytania, 1=tor zasilania, 2=tor masy,
  3=koniec-odbiornik; sort: ten sam PS → tier → liczba trafionych urządzeń.
  Wynik w `circuit_history` (record_id, devices, tier, solution_titles,
  same_ps). UI: niebieska sekcja `circuitHistoryHtml` pod podpowiedziami audytu,
  link otwiera `openDefectPreview` (rekordy zawsze w STATE.records).
- Usterka bez symbolu złącza w opisie (np. tylko "rozpięte X155" w wariancie)
  jest znajdowana przy zapytaniu o odbiorniki zasilane przez to złącze —
  regresja w test_circuit_main_path (X149/X147 vs X192).

## Asystent obwodów: faza 2 i 3 (gotowe)

- Backend `trace_circuit`: każdy koniec ma `cls` (`_end_cls`: feed/load/
  ground/coil/branch); `main_candidates` = do 6 par kotwic (max 2 na rodzaj:
  `bridge` +→+, `power` +→−, `feed` zasilanie→urządzenie, `signal`),
  pierwszy = `main_path`. Para kotwic: biegun baterii `+` (`batt`) ma rangę 0,
  szpilka urządzenia 1; remis rozstrzyga najkrótsza trasa. Odbiornik z
  zasilaniem i masą na różnych pinach dostaje syntetyczny przeskok
  `internal='device'` (frontend zwija go w jeden węzeł z dwoma pinami);
  ten sam przeskok dostaje 2-pinowy element szeregowy z „diod” w funkcji
  (X168 dioda shoreline — obie strony są plusem/sygnałem, ale prąd i tak
  przechodzi przez element). Kandydaci niosą tylko indeksy końców
  (`li/pi/ei`) + `hops` — końce są w `loads`. Projekty XLSX dla jawnego PS
  wybiera `_ps_project_rows` przede wszystkim z manifestu folderu KB
  (plik bazowy PS012055 w folderze PS012056); NIE wolno wracać do fallbacku
  „wszystkie projekty” — powtarzalne kody złączy sklejały wiązki klientów.
- Frontend: `circuitMainSelected/circuitMainBlockHtml/circuitSelectMain`
  (`cp._sel` = wybrany kandydat), chipy „Inne obwody przez ten punkt",
  odnogi grupowane nagłówkami klas (ZASILANIE/ODBIORNIKI/MASA/…),
  wachlarze z różnych węzłów nie nachodzą na siebie, sekcja „Obwód sterowania"
  (cewki przekaźników z toru) w `<details>`, klik w cewkę = nakładka
  (`circuitShowCoil`; globalny handler `[data-ent-q]` w fazie capture
  przechwytuje kliknięcia — cewka musi leżeć POZA grupą ent-link).
- Testy: `RU_DATA_DIR=... python test_circuit_main_path.py` (394, K1, F9,
  F11, X164 +→−, X303, emergency start, F27/K4 na Walii, node --check frontu,
  i18n); bez bazy projektów testy danych dają SKIP. UI w prawdziwej
  przeglądarce: `tools/dev_server_5099.py` + `tools/cdp_ui_check.js`.
- Pułapka narzędziowa: heredoc w powłoce zjada `\` i potrafi ciąć długie
  bloki — większe wstawki robić narzędziem edit/write, nie `cat <<EOF`.

