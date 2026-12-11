# Test chmurowy Rejestru Usterek na Azure — runbook

Cel: serwer centralny w chmurze Azure (30-dniowy trial), klienci desktopowi synchronizują
dane SQL, a **Baza wiedzy (schematy/raporty Zuken) nigdy nie trafia do chmury** —
zostaje na lokalnych maszynach / firmowym NAS.

Dwie niezależne zapory przed wyciekiem KB:
1. klient: `"SYNC": {"KB_ENABLED": false}` w secrets.json/config.json — sync pomija pliki KB,
2. serwer: `RU_KB_HUB_DISABLED=1` w compose — endpointy `/api/kb/hub/*` zwracają 403.

---

## 1. Provisioning Azure (portal, ~1 h)

1. **Resource group**: `rg-rejestr-test`, region **Poland Central** (fallback West Europe,
   jeśli rozmiar VM niedostępny).
2. **Maszyna wirtualna**:
   - obraz: Ubuntu Server 24.04 LTS
   - rozmiar: **Standard_B2s** (2 vCPU / 4 GB)
   - dysk: Standard SSD 64 GB
   - uwierzytelnianie: **klucz SSH** (wygenerować nowy, `.pem` zapisać bezpiecznie poza repo)
   - użytkownik: np. `azureuser`
3. **Public IP**: statyczne (Standard SKU), ustawić **DNS name label** np.
   `rejestr-usterek-adam` → FQDN `rejestr-usterek-adam.polandcentral.cloudapp.azure.com`.
4. **NSG (reguły przychodzące)** — tylko:
   - `22/tcp` — źródło: publiczne IP domu (sprawdzić np. na whatismyip.com; przy zmianie
     dynamicznego IP poprawić regułę — inaczej SSH przestanie działać)
   - `80/tcp` — Any (wymagane przez Let's Encrypt + redirect do HTTPS)
   - `443/tcp` — Any
   - **nie otwierać** 5050 ani 5432
5. **Budżet**: Cost Management → Budgets → np. $60 z alertami 50% i 80%
   (ochrona kredytu trialowego ~$200).
6. Docker na VM:
   ```bash
   ssh -i klucz.pem azureuser@<FQDN>
   # oficjalne repozytorium Docker:
   sudo apt-get update && sudo apt-get install -y ca-certificates curl
   sudo install -m 0755 -d /etc/apt/keyrings
   curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
   echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo $VERSION_CODENAME) stable" | sudo tee /etc/apt/sources.list.d/docker.list
   sudo apt-get update && sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin
   sudo usermod -aG docker $USER   # potem relogin SSH
   docker version && docker compose version
   ```

## 2. Deployment serwera

1. Lokalnie zbudować paczkę: `python tools/build_server_pack.py`
   → `build/server/rejestr_usterek_serwer/`
2. Wysłać na VM (z Git Bash; uwaga na spacje w ścieżkach):
   ```bash
   cd build/server
   tar czf rejestr_pack.tgz -C rejestr_usterek_serwer .
   scp -i klucz.pem rejestr_pack.tgz azureuser@<FQDN>:~
   ssh -i klucz.pem azureuser@<FQDN>
   mkdir -p ~/rejestr && tar xzf ~/rejestr_pack.tgz -C ~/rejestr && cd ~/rejestr
   ```
3. Konfiguracja:
   ```bash
   cp env.azure.example .env
   nano .env   # POSTGRES_PASSWORD (alfanumeryczne!), DOMAIN=<FQDN z kroku 1.3>
   ```
4. Start:
   ```bash
   docker compose -f docker-compose.pg.yml -f docker-compose.azure.yml up -d --build
   docker compose -f docker-compose.pg.yml -f docker-compose.azure.yml ps
   ```
5. Weryfikacja:
   - `curl -s http://127.0.0.1:5050/api/version` — aplikacja odpowiada lokalnie
   - z zewnątrz: `https://<FQDN>/api/version` i `/api/selfcheck` — certyfikat LE ważny
     (pierwsze wystawienie potrafi zająć 1–2 min; logi: `docker logs rejestr-usterek-caddy`)
   - `curl http://127.0.0.1:5050/api/kb/hub/manifest` → **403** (blokada KB działa)
   - `http://<FQDN>` przekierowuje na HTTPS

## 3. Seed bazy (pełna kopia SQLite → PostgreSQL)

Przygotowanie lokalne:
1. Zamknąć aplikację Rejestru; zrobić kopię `rejestr_usterek.db`.
2. `sync_service.install()` już działa na bazie (jest wołany z init_db przy normalnym
   użyciu) — kluczowe, żeby `uid` w defect_units powstawały u klienta.
3. psycopg w python-embed powinien być (migracje PG testowane lokalnie); gdyby nie:
   `python-embed\WPy64-312101\python\python.exe -m pip install "psycopg[binary]"`

Migracja przez tunel SSH (PG jest zbindowany do localhost VM):
```bash
# terminal 1 (Git Bash) — trzymać otwarty:
ssh -i klucz.pem -L 55432:127.0.0.1:5432 azureuser@<FQDN>

# terminal 2:
python-embed\WPy64-312101\python\python.exe tools\migrate_sqlite_to_pg.py ^
  --src rejestr_usterek.db --reset ^
  --dst postgresql://rejestr:<POSTGRES_PASSWORD>@127.0.0.1:55432/rejestr
```
(Skrypt nie kopiuje sync_ctl/sync_log — serwer seeduje własny instance_id; to celowe.)

Po migracji:
1. Sprawdzić raport migratora (liczby wierszy).
2. `https://<FQDN>` — logowanie admin, projekty/usterki/zestawienia widoczne.
3. **Zmienić hasło admina** (domyślne admin123!), założyć konta techników (silne hasła).
4. Opcjonalnie `tickets_public_url` = `https://<FQDN>` (Ustawienia → Działy) dla deep linków Teams.

## 4. Konfiguracja klientów desktopowych

Na każdym stanowisku (dom/praca) z aktualną wersją exe (zawierającą blokadę KB):
1. `data/secrets.json` (lub `secrets.json` w instalacji):
   ```json
   {"SYNC": {"URL": "https://<FQDN>", "KB_ENABLED": false}}
   ```
   Bez hasła — przy pierwszym sync modal logowania, potem token 30-dniowy.
2. Ustawienia → Kopie zapasowe → „Synchronizuj dane z serwerem":
   - raport push/pull bez błędów,
   - **status KB: „sync plików wyłączony"** — żaden plik KB nie może odejść,
   - na VM `ls ~/rejestr/data/"Baza wiedzy"` — pusta/nieistniejąca.
3. Test dwukierunkowy: usterka lokalnie → sync → widać w przeglądarce;
   usterka z przeglądarki → sync → widać lokalnie. Ze zdjęciem.

## 5. Operacja w trakcie testu

- **Logi**: `docker compose -f docker-compose.pg.yml -f docker-compose.azure.yml logs --tail=200 rejestr-usterek`
- **Restart VM**: kontenery wstają same (restart: unless-stopped).
- **Backup**: auto-backup `.pgdump` w `~/rejestr/data/backups` — raz w tygodniu zgrać lokalnie:
  `scp -i klucz.pem azureuser@<FQDN>:~/rejestr/data/backups/<najnowszy>.pgdump .`
- **Aktualizacja serwera** (bez SSH!): zbudować paczkę, w UI serwera:
  Kopie & Eksport → „Wgraj aktualizację serwera" → ZIP `rejestr_usterek_serwer_update_v*.zip`
  (restart ~20 s). UWAGA: pliki docker-compose/Caddyfile nie są częścią ZIP-a aktualizacji —
  ich zmiana wymaga SSH.
- **Błędy SQL na PG**: dodać `RU_DB_DEBUG=1` do env aplikacji w compose, restart, logi pokażą
  pierwszy failing SQL.
- **Re-seed danych Zuken** (tabele pochodne poza sync — „zamrożone" z momentu seeda):
  najpierw pełny sync wszystkich klientów (żeby nic nie zginęło), potem powtórzyć krok 3
  migracji z `--reset`. Świadomie kasuje dane wpisane w chmurze po ostatnim syncu.

## 6. Koniec triala

1. Zrzut końcowy: backup `.pgdump` + eksport ZIP z UI — archiwum lokalnie i na NAS.
2. Decyzja go/no-go (kryteria: sync bezstratny, latencja OK, koszt <$50/mies, KB czysta).
3. Teardown testu: usunięcie całej RG `rg-rejestr-test` (albo Stop→deallocate VM, jeśli
   decyzja jeszcze nie zapadła — dealloc nie liczy compute, tylko dysk).

## Plan B: gdyby Let's Encrypt nie wystawił certyfikatu dla cloudapp.azure.com

1. Sprawdzić logi: `docker logs rejestr-usterek-caddy` — typowo: DNS label nie rozwiązuje
   się jeszcze (propagacja) albo port 80 zamknięty w NSG.
2. Fallback tymczasowy (szyfrowany, ale z ostrzeżeniem w przeglądarce): w Caddyfile
   dopisać `tls internal` w bloku domeny — Caddy wystawia cert własnym CA.
   Exe/pywebview zwykle akceptuje po zaufaniu; do synchronizacji z exe lepsze jednak LE.
3. Ostateczny fallback: subdomena firmowej domeny z rekordem A na IP VM.

## Koszty (szacunek Poland Central, 30 dni)

| Pozycja | $/mies |
|---|---|
| VM B2s 24/7 | ~30–40 |
| Standard SSD 64 GB | ~5 |
| Statyczne public IP | ~4 |
| Transfer | ~1–2 |
| **Razem** | **~40–50** (zostaje ~$150 z kredytu) |
