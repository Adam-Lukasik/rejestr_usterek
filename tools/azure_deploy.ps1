# azure_deploy.ps1 — aktualizacja serwera Rejestru Usterek w Azure Container Apps.
# Buduje paczkę serwerową, buduje obraz w ACR (zdalnie, bez lokalnego Dockera)
# i przełącza Container App na nowy obraz.
#
# Użycie (z katalogu repo):   powershell -File tools\azure_deploy.ps1
# Wymagania: zalogowany az CLI, python-embed, wersja w app.py podbita przed buildem.

$ErrorActionPreference = "Stop"
$ROOT = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $ROOT

function az { & "C:\Program Files\Microsoft SDKs\Azure\CLI2\python.exe" -IBm azure.cli @args }

# 1. wersja z app.py
$apppy = Get-Content "app.py" -Raw -Encoding UTF8
if ($apppy -notmatch 'VERSION\s*=\s*"([^"]+)"') { throw "brak VERSION w app.py" }
$VER = $Matches[1]
$TAG = "v$VER"
Write-Host "[1/4] Wersja: $VER" -ForegroundColor Cyan

# 2. paczka serwerowa
Write-Host "[2/4] Budowa paczki serwerowej..." -ForegroundColor Cyan
& "$ROOT\python-embed\WPy64-312101\python\python.exe" tools\build_server_pack.py
if ($LASTEXITCODE -ne 0) { throw "build_server_pack nie powiódł się" }

# 3. obraz w ACR (build zdalny; klient potrafi się wywalić na kodowaniu cp1250
#    przy streamingu logów — wtedy sprawdzamy stan runu osobno)
Write-Host "[3/4] Budowa obrazu w ACR (tag $TAG)..." -ForegroundColor Cyan
$env:PYTHONUTF8 = "1"
Push-Location "$ROOT\build\server\rejestr_usterek_serwer"
# --no-wait: klient az wywala się na kodowaniu cp1250 przy streamingu logów
# builda (colorama/konsola Windows) — bez streamingu build leci w chmurze,
# a my czekamy pętlą weryfikacji tagu poniżej
az acr build -r acrrejestradam -t "rejestr-usterek:$TAG" -f Dockerfile.azure --no-wait . *> "$env:TEMP\acr-build.log" 2>&1
Pop-Location
# weryfikacja: tag musi istnieć (klient mógł paść na logowaniu mimo sukcesu builda)
Start-Sleep 10
$tags = az acr repository show-tags -n acrrejestradam --repository rejestr-usterek -o json | ConvertFrom-Json
if ($tags -notcontains $TAG) {
    Write-Host "Build jeszcze nie zakończony — czekam..." -ForegroundColor Yellow
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep 20
        $tags = az acr repository show-tags -n acrrejestradam --repository rejestr-usterek -o json | ConvertFrom-Json
        if ($tags -contains $TAG) { break }
    }
}
if ($tags -notcontains $TAG) { throw "Obraz $TAG nie pojawił się w ACR — sprawdź $env:TEMP\acr-build.log" }
Write-Host "      Obraz $TAG w ACR." -ForegroundColor Green

# 4. przełączenie aplikacji na nowy obraz
Write-Host "[4/4] Aktualizacja Container App..." -ForegroundColor Cyan
az containerapp update -n rejestr -g rg-rejestr-test --image "acrrejestradam.azurecr.io/rejestr-usterek:$TAG" | Out-Null
$fqdn = (az containerapp show -n rejestr -g rg-rejestr-test --query "properties.configuration.ingress.fqdn" -o tsv)
Start-Sleep 15
try {
    $ver = Invoke-RestMethod -Uri "https://$fqdn/api/version" -TimeoutSec 30
    Write-Host "OK — serwer odpowiada, wersja: $($ver.version) (https://$fqdn)" -ForegroundColor Green
    if ($ver.version -ne $VER) { Write-Host "UWAGA: serwer raportuje $($ver.version) zamiast $VER — replika mogła jeszcze nie dojść, sprawdź za chwilę." -ForegroundColor Yellow }
} catch {
    Write-Host "Serwer jeszcze nie odpowiada — sprawdź za minutę: https://$fqdn/api/version" -ForegroundColor Yellow
}
