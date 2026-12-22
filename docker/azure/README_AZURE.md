# Test chmurowy Rejestru Usterek na Azure — runbook (serverless)

Cel: serwer centralny w chmurze Azure (30-dniowy trial), klienci desktopowi synchronizują
dane SQL, a **Baza wiedzy (schematy/raporty Zuken) nigdy nie trafia do chmury** —
zostaje na lokalnych maszynach / firmowym NAS.

> **Uwaga historyczna:** pierwotny plan zakładał VM Linux + docker-compose + Caddy
> (pliki `docker-compose.azure.yml`/`Caddyfile` zostały w repo jako wariant VM).
> Trial Azure ma zerowe kwoty na wszystkie rodziny VM (auto-zwiększenie odrzucane),
> dlatego wdrożenie poszło w serverless: Container Apps + PostgreSQL Flexible Server.

## Architektura (wdrożona 11.12.2026)

```
[PC dom] exe+SQLite+lokalna KB      [PC praca] exe+SQLite+KB na NAS      [technicy] przeglądarka
        \____ HTTPS (sync SQL) ____/                    ________________/
                              v
        Azure Container Apps (polandcentral)
          aplikacja 'rejestr' — rejestr.mangodesert-967081d4.polandcentral.azurecontainerapps.io
          TLS automatyczny (certyfikat *.azurecontainerapps.io), ingress 443→5050
          obraz z ACR acrrejestradam.azurecr.io/rejestr-usterek:v<VER>
          wolumen Azure Files (appdata) → /app/data (config, backupy .pgdump)
          env: RU_DB_ENGINE=postgres, RU_DATABASE_URL (secret), RU_KB_HUB_DISABLED=1
                              v
        PostgreSQL Flexible Server 'pg-rejestr' (B1ms, PG15, polandcentral)
          firewall: IP domu Adama + 'azure-services' (0.0.0.0 = ruch wewnętrzny Azure)
          baza 'rejestr' (kolacja C), user rejestradmin
```

Zasoby w RG `rg-rejestr-test`: Container App + env `env-rejestr`, PG flex `pg-rejestr`,
ACR `acrrejestradam`, storage `strejestradam` (share `appdata`).

Dwie zapory KB: klient `"SYNC": {"KB_ENABLED": false}` + serwer `RU_KB_HUB_DISABLED=1`.

## Codzienna operacja

### Aktualizacja serwera (nowa wersja kodu)

```
powershell -ExecutionPolicy Bypass -File tools\azure_deploy.ps1
```

(Bypass — polityka wykonywania blokuje skrypty na czystym Windows; skrypt ma BOM
UTF-8, bez niego PS 5.1 czyta polskie znaki jako cp1250 i parser pada. Build ACR
leci z `--no-wait` — streaming logów az cli wywala się na cp1250/colorama,
skrypt czeka pętlą weryfikacji tagu.)

Skrypt: buduje paczkę serwerową → `az acr build` (obraz w chmurze, bez lokalnego
Dockera) → `az containerapp update` → weryfikacja `/api/version`.
**Podbić VERSION w app.py przed uruchomieniem.** Upload ZIP przez /api/server-update
NIE utrzymuje się (system plików kontenera efemeryczny) — nie używać.

### Logi i diagnostyka

```
az containerapp logs show -n rejestr -g rg-rejestr-test --tail 100
az containerapp show -n rejestr -g rg-rejestr-test --query "properties.runningStatus"
```

Błędy SQL na PG: dodać do env aplikacji `RU_DB_DEBUG=1`
(`az containerapp update -n rejestr -g rg-rejestr-test --set-env-vars RU_DB_DEBUG=1`).

### Backup

Auto-backup `.pgdump` działa sam w kontenerze do `/app/data/backups` (Azure Files).
Zgrywanie lokalnie — pliki są w udziale `appdata` konta `strejestradam`
(portal → Storage account → File shares → appdata → backups). Raz w tygodniu
warto zgrać najnowszy `.pgdump` na lokalny dysk/NAS.

### Restart / zatrzymanie

- Restart repliki: `az containerapp revision restart -n rejestr -g rg-rejestr-test --revision <rev>`
- Zatrzymanie na czas nieużywania: `az containerapp scale -n rejestr -g rg-rejestr-test --min-replicas 0 --max-replicas 1`
  (pierwsze żądanie potem = cold start ~20-30 s).

## Hasła i sekrety (poza repo)

- hasło PG admina i klucz storage: `%TEMP%\pg-admin-pw.txt` / `storage-key.txt` / `acr-pw.txt`
  (zapisane przy wdrożeniu — przenieść do menedżera haseł!)
- zmiana hasła PG: `az postgres flexible-server update -n pg-rejestr -g rg-rejestr-test -p <nowe>`
  + aktualizacja sekretu `dburl` w Container App
  (`az containerapp secret set` / update --set-env-vars nie wystarczy — secret!)
- rejestradmin to superuser konta — na produkcji warto zrobić osobnego usera aplikacji.

## Seed bazy (powtórzenie / re-seed danych Zuken)

Tabele pochodne Zuken są poza sync — dane Zuken w chmurze „zamrożone" z momentu seeda.
Re-seed po pełnym syncu wszystkich klientów (inaczej chmurowe edycje bez synca zginą):

1. Spójna kopia lokalnej bazy (może być przy otwartej aplikacji — sqlite backup API)
2. Firewall PG: przy zmianie IP domu poprawić regułę `adam-dom`
   (`az postgres flexible-server firewall-rule update --server-name pg-rejestr -g rg-rejestr-test --name adam-dom --start-ip-address <IP>`)
3. `python tools\migrate_sqlite_to_pg.py --src <kopia>.db --reset --dst postgresql://rejestradmin:<pw>@pg-rejestr.postgres.database.azure.com:5432/rejestr?sslmode=require`
4. Restart repliki kontenera (pool ma martwe połączenia po DROP SCHEMA).

## Konfiguracja klienta desktopowego

`data/secrets.json` (albo secrets.json obok exe):
```json
{"SYNC": {"URL": "https://rejestr.mangodesert-967081d4.polandcentral.azurecontainerapps.io", "KB_ENABLED": false}}
```
Przy pierwszym sync modal logowania (konto z serwera), potem token 30-dniowy.

## Koszty (szacunek, polandcentral)

| Pozycja | $/mies |
|---|---|
| Container Apps 0.5 vCPU/1Gi 24/7 | ~20–30 |
| PG Flexible B1ms (750h/mies gratis w trialu, potem ~15) | ~0–15 |
| Azure Files + ACR Basic + transfer | ~7 |
| **Razem** | **~30–50** (zostaje zapas z ~183 kredytu) |

## Teardown

Całość: `az group delete -g rg-rejestr-test --yes` — kasuje WSZYSTKO łącznie z bazą.
Przed teardown: zgrać końcowy `.pgdump` z Azure Files!
