import os
import sys
import subprocess
import sqlite3
import json
import base64
import hashlib
import secrets
import re
import shutil
import zipfile
import smtplib
import io
import tempfile
import urllib.request
import urllib.parse
from pathlib import Path
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import uuid as _uuid
import threading
import time
from datetime import datetime as _dt, timedelta as _td
from functools import wraps
from flask import Flask, send_from_directory, request, jsonify, Response
import db_layer
import sync_service
import kb_sync_service
import zuken_service
import backup_service
import schema_audit
import tickets_service
import notify_service


SUPPORTED_LANGS = ("pl", "en", "de")


def translate_text(text: str, src: str, dst: str) -> str:
    """Automatycznie tłumaczy tekst z języka `src` na język `dst`."""
    if not text or not str(text).strip() or src == dst:
        return ""
    text_str = str(text).strip()
    try:
        url = ("https://translate.googleapis.com/translate_a/single?client=gtx"
               f"&sl={src}&tl={dst}&dt=t&q=" + urllib.parse.quote(text_str))
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        with urllib.request.urlopen(req, timeout=4.0) as res:
            data = json.loads(res.read().decode("utf-8"))
            translated = "".join([segment[0] for segment in data[0] if segment and segment[0]])
            return translated.strip()
    except Exception as e:
        print(f"[TRANSLATE ERROR] Nie udało się przetłumaczyć {src}->{dst}: {e}")
        return ""


def translate_pl_to_en(text: str) -> str:
    """Automatycznie tłumaczy tekst z języka polskiego na angielski."""
    return translate_text(text, "pl", "en")


def _sync_lang_fields(typed, lang, old_pl="", old_en="", old_de=""):
    """Rozdziela wpisany tekst na kolumnę jego języka i tłumaczy na pozostałe.

    `typed` – tekst wpisany przez użytkownika, `lang` – język interfejsu.
    Zwraca krotkę (pl, en, de) do zapisu w kolumnach. Gdy tekst się nie zmienił,
    zachowuje istniejące tłumaczenia; puste kolumny są uzupełniane (backfill).
    """
    cols = {"pl": old_pl or "", "en": old_en or "", "de": old_de or ""}
    src = (typed or "").strip()
    if lang not in cols:
        lang = "pl"
    # Tekst może być prefillem z innej kolumny językowej (fallback w formularzu)
    if src and src != cols[lang].strip():
        for other in cols:
            if other != lang and src == cols[other].strip():
                lang = other
                break
    changed = src != cols[lang].strip()
    if changed:
        cols[lang] = src
        if not src and lang == "pl":
            cols["en"] = ""
            cols["de"] = ""
    if src:
        for tgt in cols:
            if tgt == lang:
                continue
            if changed or not cols[tgt].strip():
                tr = translate_text(src, lang, tgt)
                if tr:
                    cols[tgt] = tr
    return cols["pl"], cols["en"], cols["de"]


try:
    from PIL import Image as _PILImage
    _PIL_OK = True
except ImportError:
    _PIL_OK = False

def generate_pdf_thumb_bytes(raw_pdf_bytes: bytes, max_size=(160, 200)) -> bytes:
    """Generuje miniaturkę JPG 1. strony PDF przy użyciu pypdfium2."""
    if not _PIL_OK or not raw_pdf_bytes:
        return None
    try:
        import pypdfium2 as pdfium
        pdf = pdfium.PdfDocument(raw_pdf_bytes)
        if len(pdf) == 0:
            return None
        page = pdf[0]
        pil_img = page.render(scale=1.5).to_pil()
        pil_img.thumbnail(max_size, _PILImage.Resampling.LANCZOS)
        buf = io.BytesIO()
        pil_img.convert("RGB").save(buf, format="JPEG", quality=85)
        return buf.getvalue()
    except Exception as e:
        return None

def optimize_image_bytes(raw_bytes: bytes, max_dim: int = 1920, quality: int = 85) -> bytes:
    """Automatycznie przeskalowuje i kompresuje zdjęcie (JPEG 85%, max 1920px), redukując rozmiar o ~90%."""
    if not _PIL_OK or not raw_bytes:
        return raw_bytes
    try:
        img = _PILImage.open(io.BytesIO(raw_bytes))
        if img.mode in ('RGBA', 'P', 'LA'):
            bg = _PILImage.new('RGB', img.size, (255, 255, 255))
            if img.mode == 'P':
                img = img.convert('RGBA')
            bg.paste(img, mask=img.split()[-1] if 'A' in img.getbands() else None)
            img = bg
        elif img.mode != 'RGB':
            img = img.convert('RGB')

        w, h = img.size
        if max(w, h) > max_dim:
            scale = max_dim / max(w, h)
            new_w, new_h = int(w * scale), int(h * scale)
            img = img.resize((new_w, new_h), _PILImage.LANCZOS)

        buf = io.BytesIO()
        img.save(buf, format='JPEG', quality=quality, optimize=True)
        res = buf.getvalue()
        if len(res) < len(raw_bytes):
            return res
        return raw_bytes
    except Exception:
        return raw_bytes

app = Flask(__name__)
# Limit uploadu dla paczek synchronizacyjnych / backupów (baza + Baza wiedzy)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024 * 1024

VERSION = "4.0.0"
# Epoka danych Zuken: podbić, gdy wydanie wymaga ponownej generacji
# zestawień + skanu kontroli schematów (nowe/zmienione detektory,
# format cache PDF, łatki itd.). Zwykłe poprawki UI/tekstów -> bez zmiany.
DATA_VERSION = 3

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# STATIC_DIR — zasoby kodu (UI, migracje, narzędzia); DATA_DIR — dane użytkownika
# (baza, config, backupy, Baza wiedzy). W buildzie Nuitka launcher ustawia zmienne
# środowiskowe; w trybie deweloperskim oba wskazują katalog repozytorium.
STATIC_DIR = os.environ.get("RU_STATIC_DIR") or BASE_DIR
DATA_DIR = os.environ.get("RU_DATA_DIR") or BASE_DIR
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
SECRETS_PATH = os.path.join(DATA_DIR, "secrets.json")

def load_config():
    cfg = {
        "DB_PATH": "rejestr_usterek.db",
        "HOST": "127.0.0.1",
        "PORT": 5000,
        "BACKUP_DIR": "backups",
        "AUTO_BACKUP_ENABLED": True,
        "AUTO_BACKUP_KEEP": 15,
        "AUTO_BACKUP_INCLUDE_KB": False,
        "DEV_USERS": [],
        "SMTP": {
            "ENABLED": False,
            "SERVER": "smtp.twojafirma.pl",
            "PORT": 587,
            "USE_TLS": True,
            "USER": "rejestr-usterek@twojafirma.pl",
            "PASSWORD": "",
            "SENDER_NAME": "Rejestr Usterek — Powiadomienia"
        }
    }
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception as e:
            print(f"[CFG] Błąd wczytywania config.json: {e}")
    # Sekrety (hasło SMTP itp.) — plik lokalny, poza repo i poza paczką instalacyjną.
    # Wartości z secrets.json nadpisują odpowiadające im klucze z config.json.
    if os.path.exists(SECRETS_PATH):
        try:
            with open(SECRETS_PATH, "r", encoding="utf-8") as f:
                sec = json.load(f)
            for k, v in sec.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
        except Exception as e:
            print(f"[CFG] Błąd wczytywania secrets.json: {e}")
    return cfg

CFG = load_config()

# Ścieżka do pliku bazy SQLite
DB_PATH = CFG.get("DB_PATH", "rejestr_usterek.db")
if not os.path.isabs(DB_PATH):
    DB_PATH = os.path.join(DATA_DIR, DB_PATH)

# Konfiguracja modułu kopii zapasowych i serwisu Zuken (ścieżki z config.json)
db_layer.configure(CFG)
backup_service.configure(DB_PATH, CFG, DATA_DIR)
zuken_service.configure(DB_PATH, DATA_DIR)
tickets_service.configure(lambda: DB_PATH)
notify_service.configure(lambda: DB_PATH)
notify_service.start_digest_scheduler()

def get_db_connection():
    return db_layer.connect(DB_PATH, wal=True)

def checkpoint_wal(conn=None):
    """Wymusza natychmiastowe przepisanie zmian z pliku WAL do pliku rejestr_usterek.db."""
    close_after = False
    if conn is None:
        try:
            conn = get_db_connection()
            close_after = True
        except Exception:
            return
    try:
        conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
    except Exception as e:
        pass
    finally:
        if close_after:
            try:
                conn.close()
            except Exception:
                pass


def _run_migrations():
    """Aplikuje migracje danych z STATIC_DIR/migrations/*.sql (nazwa = wersja, sortowane).

    Paczki aktualizacji dostarczają migracje razem z kodem — dzięki temu zmiany
    „systemowe" (np. standardowe pinouty złączy, aliasy firmowe) trafiają do
    każdej bazy użytkowników po update, niezależnie od ich danych.
    UWAGA: skrypty powinny być idempotentne (INSERT OR REPLACE itd.) — przy
    błędzie w połowie plik nie zostanie oznaczony i ponowi się przy następnym starcie.
    """
    mig_dir = os.path.join(STATIC_DIR, "migrations")
    if not os.path.isdir(mig_dir):
        return
    files = sorted(f for f in os.listdir(mig_dir) if f.lower().endswith(".sql"))
    if not files:
        return
    conn = get_db_connection()
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
        applied = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
        for fname in files:
            if fname in applied:
                continue
            try:
                with open(os.path.join(mig_dir, fname), "r", encoding="utf-8") as f:
                    conn.executescript(f.read())
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (fname, _dt.now().isoformat(timespec="seconds")))
                conn.commit()
                print(f"[MIGRACJA] Zastosowano {fname}")
            except Exception as e:
                print(f"[MIGRACJA] Błąd w {fname}: {e}")
    finally:
        conn.close()


def _mark_deleted(cursor, table_name, row_id):
    """Zapisuje tombstone usuniętego wiersza — potrzebne przy scalaniu baz
    między komputerami (usunięcie propaguje się zamiast „wskrzeszać" rekord)."""
    try:
        cursor.execute(
            "INSERT OR REPLACE INTO sync_tombstones (table_name, row_id, deleted_at) VALUES (?,?,?)",
            (table_name, row_id, _dt.now().isoformat(timespec="seconds")))
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════════
# BEZPIECZEŃSTWO I HASZOWANIE HASEŁ
# ═══════════════════════════════════════════════════════════════════
def hash_password(password: str, salt: str = None) -> tuple[str, str]:
    """Zwraca (hash_hex, salt_hex) używając PBKDF2-HMAC-SHA256."""
    if not salt:
        salt = secrets.token_hex(16)
    pw_hash = hashlib.pbkdf2_hmac(
        'sha256',
        password.encode('utf-8'),
        salt.encode('utf-8'),
        iterations=100_000
    ).hex()
    return pw_hash, salt

def verify_password(password: str, stored_hash: str, stored_salt: str) -> bool:
    """Weryfikuje hasło względem zapisanego hasha i soli."""
    pw_hash, _ = hash_password(password, stored_salt)
    return secrets.compare_digest(pw_hash, stored_hash)

def get_user_from_token(token: str):
    """Zwraca słownik z danymi użytkownika lub None jeśli token jest nieprawidłowy/wygasł."""
    if not token:
        return None
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT u.id, u.username, u.full_name, u.email, u.phone, u.role, u.is_active, u.must_change_password, u.is_dev, u.department, u.is_manager, u.teams_webhook, u.is_ticket_admin, t.expires_at
            FROM auth_tokens t
            JOIN users u ON t.user_id = u.id
            WHERE t.token = ? AND u.is_active = 1
        """, (token,))
        row = cursor.fetchone()
        if not row:
            return None
        expires_at = _dt.fromisoformat(row["expires_at"])
        if _dt.now() > expires_at:
            cursor.execute("DELETE FROM auth_tokens WHERE token = ?", (token,))
            conn.commit()
            return None
        return dict(row)
    finally:
        conn.close()

def get_current_user():
    """Pobiera aktualnie zalogowanego użytkownika z nagłówka Authorization lub parametru token."""
    auth_header = request.headers.get("Authorization", "")
    token = ""
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    elif "X-Auth-Token" in request.headers:
        token = request.headers.get("X-Auth-Token", "").strip()
    else:
        token = request.args.get("token", "").strip()
    return get_user_from_token(token)


# ═══════════════════════════════════════════════════════════════════
# KOMUNIKATY SERWEROWE (PL / EN / DE) — wybór wg nagłówka X-App-Lang
# ═══════════════════════════════════════════════════════════════════
SRV_MSG = {
    "smtpDisabled": {"pl": "Obsługa SMTP jest wyłączona w konfiguracji serwera.", "en": "SMTP support is disabled in the server configuration.", "de": "SMTP-Unterstützung ist in der Serverkonfiguration deaktiviert."},
    "noEmail": {"pl": "Użytkownik nie posiada prawidłowego adresu e-mail.", "en": "The user has no valid e-mail address.", "de": "Der Benutzer hat keine gültige E-Mail-Adresse."},
    "codeSent": {"pl": "Wiadomość z kodem została wysłana.", "en": "The code message has been sent.", "de": "Die Nachricht mit dem Code wurde gesendet."},
    "emailErr": {"pl": "Błąd wysyłania e-mail: {v}", "en": "E-mail sending error: {v}", "de": "Fehler beim E-Mail-Versand: {v}"},
    "resetEmailSubject": {"pl": "Kod resetowania hasła — Rejestr Usterek: {v}", "en": "Password reset code — Defect Registry: {v}", "de": "Passwort-Reset-Code — Mängelregister: {v}"},
    "resetEmailBody": {
        "pl": "Witaj {u},\n\nOtrzymaliśmy prośbę o zresetowanie hasła do Twojego konta w systemie Rejestr Usterek.\n\nTwój jednorazowy kod weryfikacyjny to:\n====================\n   {c}\n====================\n\nKod jest ważny przez 15 minut.\nJeśli to nie Ty prosiłeś o reset hasła, zignoruj tę wiadomość.\n\nPozdrawiamy,\nZespół Rejestru Usterek\n",
        "en": "Hello {u},\n\nWe received a request to reset the password for your Defect Registry account.\n\nYour one-time verification code is:\n====================\n   {c}\n====================\n\nThe code is valid for 15 minutes.\nIf you did not request a password reset, ignore this message.\n\nRegards,\nThe Defect Registry Team\n",
        "de": "Hallo {u},\n\nWir haben eine Anfrage zum Zurücksetzen des Passworts für Ihr Mängelregister-Konto erhalten.\n\nIhr einmaliger Bestätigungscode lautet:\n====================\n   {c}\n====================\n\nDer Code ist 15 Minuten gültig.\nFalls Sie kein Zurücksetzen angefordert haben, ignorieren Sie diese Nachricht.\n\nMit freundlichen Grüßen,\nIhr Mängelregister-Team\n",
    },
    "kbSyncDisabled": {"pl": "Synchronizacja plików Bazy wiedzy jest wyłączona na tym stanowisku (SYNC.KB_ENABLED=false) — Baza wiedzy zostaje lokalna.", "en": "Knowledge base file sync is disabled on this machine (SYNC.KB_ENABLED=false) — the knowledge base stays local.", "de": "Die Synchronisation der Wissensdatenbank-Dateien ist auf diesem Arbeitsplatz deaktiviert (SYNC.KB_ENABLED=false) — die Wissensdatenbank bleibt lokal."},
    "kbHubDisabled": {"pl": "Serwer nie przyjmuje plików Bazy wiedzy (RU_KB_HUB_DISABLED) — Baza wiedzy nie trafia do chmury.", "en": "The server does not accept knowledge base files (RU_KB_HUB_DISABLED) — the knowledge base is kept out of the cloud.", "de": "Der Server akzeptiert keine Wissensdatenbank-Dateien (RU_KB_HUB_DISABLED) — die Wissensdatenbank gelangt nicht in die Cloud."},
    "loginRequired": {"pl": "Podaj login i hasło.", "en": "Enter username and password.", "de": "Benutzername und Passwort eingeben."},
    "badLogin": {"pl": "Nieprawidłowy login lub hasło.", "en": "Invalid username or password.", "de": "Ungültiger Benutzername oder Passwort."},
    "accountBlocked": {"pl": "To konto zostało zablokowane. Skontaktuj się z Administratorem.", "en": "This account has been blocked. Contact the Administrator.", "de": "Dieses Konto wurde gesperrt. Wenden Sie sich an den Administrator."},
    "sessionExpired": {"pl": "Niezalogowany lub sesja wygasła.", "en": "Not logged in or session expired.", "de": "Nicht angemeldet oder Sitzung abgelaufen."},
    "pwTooShort": {"pl": "Nowe hasło musi mieć co najmniej 4 znaki.", "en": "The new password must be at least 4 characters.", "de": "Das neue Passwort muss mindestens 4 Zeichen haben."},
    "userNotFound": {"pl": "Nie znaleziono użytkownika.", "en": "User not found.", "de": "Benutzer nicht gefunden."},
    "currentPwWrong": {"pl": "Aktualne hasło jest nieprawidłowe.", "en": "The current password is incorrect.", "de": "Das aktuelle Passwort ist falsch."},
    "pwChanged": {"pl": "Hasło zostało pomyślnie zmienione.", "en": "Password changed successfully.", "de": "Passwort erfolgreich geändert."},
    "resetInfoMsg": {"pl": "Jeśli podany login/e-mail istnieje w bazie, wysłano kod weryfikacyjny lub skontaktuj się z Administratorem.", "en": "If the given username/e-mail exists, a verification code has been sent — otherwise contact the Administrator.", "de": "Falls der angegebene Benutzername/die E-Mail existiert, wurde ein Bestätigungscode gesendet — andernfalls wenden Sie sich an den Administrator."},
    "codeGeneratedNoMail": {"pl": "Kod został wygenerowany. W przypadku braku skonfigurowanej poczty poproś Administratora o bezpośredni reset hasła.", "en": "The code has been generated. If no mail is configured, ask the Administrator for a direct password reset.", "de": "Der Code wurde generiert. Falls keine E-Mail konfiguriert ist, bitten Sie den Administrator um ein direktes Zurücksetzen des Passworts."},
    "codeAndPwRequired": {"pl": "Podaj kod weryfikacyjny i nowe hasło.", "en": "Enter the verification code and new password.", "de": "Bestätigungscode und neues Passwort eingeben."},
    "badCode": {"pl": "Nieprawidłowy lub wygasły kod weryfikacyjny.", "en": "Invalid or expired verification code.", "de": "Ungültiger oder abgelaufener Bestätigungscode."},
    "codeExpired": {"pl": "Kod weryfikacyjny wygasł (ważność 15 minut).", "en": "Verification code expired (valid for 15 minutes).", "de": "Bestätigungscode abgelaufen (15 Minuten gültig)."},
    "pwReset": {"pl": "Hasło zostało pomyślnie zresetowane. Możesz się zalogować.", "en": "Password reset successfully. You can now sign in.", "de": "Passwort erfolgreich zurückgesetzt. Sie können sich jetzt anmelden."},
    "userFieldsRequired": {"pl": "Pola 'Login' oraz 'Imię i Nazwisko' są wymagane.", "en": "'Login' and 'Full name' fields are required.", "de": "Die Felder 'Login' und 'Vor- und Nachname' sind erforderlich."},
    "badRole": {"pl": "Nieprawidłowa rola użytkownika.", "en": "Invalid user role.", "de": "Ungültige Benutzerrolle."},
    "devRequired": {"pl": "Wymagane uprawnienia dewelopera.", "en": "Developer privileges required.", "de": "Entwicklerrechte erforderlich."},
    "badRole2": {"pl": "Nieprawidłowa rola.", "en": "Invalid role.", "de": "Ungültige Rolle."},
    "userExists": {"pl": "Użytkownik o loginie '{v}' już istnieje.", "en": "User with login '{v}' already exists.", "de": "Benutzer mit Login '{v}' existiert bereits."},
    "fullNameRequired": {"pl": "Pole 'Imię i Nazwisko' jest wymagane.", "en": "'Full name' field is required.", "de": "Das Feld 'Vor- und Nachname' ist erforderlich."},
    "cantSelfDemote": {"pl": "Nie możesz odebrać sobie uprawnień administratora ani zablokować własnego konta.", "en": "You cannot revoke your own administrator rights or block your own account.", "de": "Sie können sich nicht selbst die Administratorrechte entziehen oder Ihr eigenes Konto sperren."},
    "loginTaken": {"pl": "Login '{v}' jest już zajęty przez innego użytkownika.", "en": "Login '{v}' is already taken by another user.", "de": "Login '{v}' ist bereits von einem anderen Benutzer vergeben."},
    "cantSelfDelete": {"pl": "Nie możesz usunąć własnego konta.", "en": "You cannot delete your own account.", "de": "Sie können Ihr eigenes Konto nicht löschen."},
    "maxPhotosVariant": {"pl": "Maksymalnie 6 zdjęć na wariant rozwiązania.", "en": "Maximum 6 photos per solution variant.", "de": "Maximal 6 Fotos pro Lösungsvariante."},
    "maxDocsVariant": {"pl": "Maksymalnie 6 dokumentów na wariant.", "en": "Maximum 6 documents per variant.", "de": "Maximal 6 Dokumente pro Variante."},
    "maxPhotosDefect": {"pl": "Maksymalnie 6 zdjęć na usterkę.", "en": "Maximum 6 photos per defect.", "de": "Maximal 6 Fotos pro Mangel."},
    "openErr": {"pl": "Błąd otwierania: {v}", "en": "Opening error: {v}", "de": "Fehler beim Öffnen: {v}"},
    "walMerged": {"pl": "Baza została w 100% scalona do pliku rejestr_usterek.db. Możesz bezpiecznie skopiować ten plik na pendrive!", "en": "The database has been 100% merged into rejestr_usterek.db. You can safely copy this file to a USB drive!", "de": "Die Datenbank wurde zu 100% in die Datei rejestr_usterek.db zusammengeführt. Sie können diese Datei sicher auf einen USB-Stick kopieren!"},
    "schematicNotFound": {"pl": "Schemat PDF nie został znaleziony w bazie.", "en": "PDF schematic not found in the database.", "de": "PDF-Schaltplan nicht in der Datenbank gefunden."},
    "schematicNotFound2": {"pl": "Schemat nie został odnaleziony w bazie.", "en": "Schematic not found in the database.", "de": "Schaltplan nicht in der Datenbank gefunden."},
    "prefixDescRequired": {"pl": "Prefiks i opis PL są wymagane.", "en": "Prefix and PL description are required.", "de": "Präfix und PL-Beschreibung sind erforderlich."},
    "prefixSaved": {"pl": "Zapisano skrót {v}", "en": "Abbreviation {v} saved", "de": "Abkürzung {v} gespeichert"},
    "photoNotFound": {"pl": "Plik zdjęcia nie istnieje.", "en": "Photo file does not exist.", "de": "Fotodatei existiert nicht."},
    "artNrPhotoRequired": {"pl": "Wymagany numer artykułu oraz dane zdjęcia.", "en": "Article number and photo data are required.", "de": "Artikelnummer und Fotodaten sind erforderlich."},
    "photoSavedKb": {"pl": "Zapisano zdjęcie komponentu w Bazie wiedzy.", "en": "Component photo saved in the Knowledge Base.", "de": "Komponentenfoto in der Wissensdatenbank gespeichert."},
    "artNrRequired": {"pl": "Wymagany numer artykułu.", "en": "Article number is required.", "de": "Artikelnummer ist erforderlich."},
    "photoFetched": {"pl": "Pobrano i zoptymalizowano zdjęcie.", "en": "Photo downloaded and optimized.", "de": "Foto heruntergeladen und optimiert."},
    "fetchFail": {"pl": "Nie udało się pobrać zdjęcia.", "en": "Failed to download the photo.", "de": "Foto konnte nicht heruntergeladen werden."},
    "psQRequired": {"pl": "Parametry ps i q są wymagane.", "en": "Parameters ps and q are required.", "de": "Parameter ps und q sind erforderlich."},
    "mustLogin": {"pl": "Wymagane zalogowanie.", "en": "Login required.", "de": "Anmeldung erforderlich."},
    "loginOrEmail": {"pl": "Podaj login lub adres e-mail.", "en": "Enter username or e-mail address.", "de": "Benutzername oder E-Mail-Adresse eingeben."},
    "adminRequired": {"pl": "Wymagane uprawnienia administratora.", "en": "Administrator privileges required.", "de": "Administratorrechte erforderlich."},
    "loginFieldRequired": {"pl": "Pole 'Login' jest wymagane.", "en": "'Login' field is required.", "de": "Das Feld 'Login' ist erforderlich."},
    "fieldRequired": {"pl": "Pole {v} jest wymagane.", "en": "Field {v} is required.", "de": "Feld {v} ist erforderlich."},
    "variantN": {"pl": "Wariant {n}", "en": "Variant {n}", "de": "Variante {n}"},
    "notFound": {"pl": "Nie znaleziono.", "en": "Not found.", "de": "Nicht gefunden."},
    "ticketForbidden": {"pl": "Brak uprawnień do tej operacji na zgłoszeniu.", "en": "Insufficient permissions for this ticket operation.", "de": "Unzureichende Berechtigungen für diesen Vorgang am Ticket."},
    "ticketAdminRequired": {"pl": "Wymagane uprawnienia administratora Systemu Zgłoszeń.", "en": "Ticket system administrator privileges required.", "de": "Administratorrechte für das Ticketsystem erforderlich."},
    "badStatusTransition": {"pl": "Niedozwolone przejście statusu zgłoszenia.", "en": "Invalid ticket status transition.", "de": "Ungültiger Ticket-Statusübergang."},
    "notServerMode": {"pl": "System Zgłoszeń jest dostępny tylko na serwerze centralnym.", "en": "The ticket system is only available on the central server.", "de": "Das Ticketsystem ist nur auf dem zentralen Server verfügbar."},
    "deptRequired": {"pl": "Wybierz prawidłowy dział zgłoszenia.", "en": "Select a valid ticket department.", "de": "Wählen Sie eine gültige Abteilung für das Ticket."},
    "badTicketType": {"pl": "Nieprawidłowy typ zgłoszenia.", "en": "Invalid ticket type.", "de": "Ungültiger Tickettyp."},
    "badPriority": {"pl": "Nieprawidłowy priorytet zgłoszenia.", "en": "Invalid ticket priority.", "de": "Ungültige Ticketpriorität."},
    "badDueDate": {"pl": "Nieprawidłowy format terminu (YYYY-MM-DD).", "en": "Invalid due date format (YYYY-MM-DD).", "de": "Ungültiges Fristformat (JJJJ-MM-TT)."},
    "assigneeNotInDept": {"pl": "Wykonawca nie należy do działu zgłoszenia (administrator zgłoszeń może przydzielać dowolnie).", "en": "Assignee does not belong to the ticket department (ticket admin may assign anyone).", "de": "Der Bearbeiter gehört nicht zur Ticket-Abteilung (Ticket-Admin kann beliebig zuweisen)."},
    "reasonRequired": {"pl": "Podaj powód cofnięcia zgłoszenia do realizacji.", "en": "Provide a reason for returning the ticket to in-progress.", "de": "Geben Sie einen Grund für die Rückführung des Tickets in Bearbeitung an."},
    "ticketFieldsRequired": {"pl": "Pola 'Tytuł', 'Typ' i 'Dział' są wymagane.", "en": "'Title', 'Type' and 'Department' fields are required.", "de": "Die Felder 'Titel', 'Typ' und 'Abteilung' sind erforderlich."},
    "deptInUse": {"pl": "Nie można usunąć działu — istnieją zgłoszenia lub użytkownicy przypisani do niego.", "en": "Cannot delete department — tickets or users are assigned to it.", "de": "Abteilung kann nicht gelöscht werden — Tickets oder Benutzer sind ihr zugeordnet."},
    "deptExists": {"pl": "Dział o kluczu '{v}' już istnieje.", "en": "Department with key '{v}' already exists.", "de": "Abteilung mit Schlüssel '{v}' existiert bereits."},
    "deptFieldsRequired": {"pl": "Pola 'Klucz' i 'Nazwa' działu są wymagane.", "en": "Department 'Key' and 'Name' fields are required.", "de": "Die Felder 'Schlüssel' und 'Name' der Abteilung sind erforderlich."},
    "operatorRoleOnly": {"pl": "Administrator zgłoszeń może zakładać wyłącznie konta z rolą 'operator'.", "en": "Ticket admin may only create accounts with the 'operator' role.", "de": "Ticket-Admin darf nur Konten mit der Rolle 'operator' anlegen."},
    "operatorForbidden": {"pl": "To konto ma dostęp wyłącznie do Systemu Zgłoszeń.", "en": "This account has access only to the ticket system.", "de": "Dieses Konto hat nur Zugriff auf das Ticketsystem."},
    "ticketConflict": {"pl": "Zgłoszenie zostało w międzyczasie zmienione przez kogoś innego — odśwież i spróbuj ponownie.", "en": "The ticket was modified by someone else — refresh and try again.", "de": "Das Ticket wurde inzwischen von jemand anderem geändert — bitte aktualisieren und erneut versuchen."},
    "docNotFound": {"pl": "Nie znaleziono dokumentu.", "en": "Document not found.", "de": "Dokument nicht gefunden."},
    "noThumb": {"pl": "Brak miniaturki", "en": "No thumbnail", "de": "Keine Miniaturansicht"},
    "fileNotFound": {"pl": "Nie znaleziono pliku.", "en": "File not found.", "de": "Datei nicht gefunden."},
    "physFileMissing": {"pl": "Plik fizyczny {v} nie istnieje.", "en": "Physical file {v} does not exist.", "de": "Physische Datei {v} existiert nicht."},
    "noE3sFile": {"pl": "Nie znaleziono pliku projektu .e3s dla tego schematu.", "en": "No .e3s project file found for this schematic.", "de": "Keine .e3s-Projektdatei für diesen Schaltplan gefunden."},
    "articleOrQuery": {"pl": "Wymagany parametr 'article' lub 'query'.", "en": "Parameter 'article' or 'query' is required.", "de": "Parameter 'article' oder 'query' ist erforderlich."},
    "psRequired": {"pl": "Wymagany numer projektu PS.", "en": "PS project number is required.", "de": "PS-Projektnummer ist erforderlich."},
    "psParamRequired": {"pl": "Parametr ps jest wymagany.", "en": "Parameter ps is required.", "de": "Parameter ps ist erforderlich."},
    "batchStopSignal": {"pl": "Wysłano sygnał zatrzymania zadania.", "en": "Stop signal sent to the task.", "de": "Stoppsignal an die Aufgabe gesendet."},
    "noBatchRunning": {"pl": "Żadne zadanie masowe nie jest obecnie uruchomione.", "en": "No batch task is currently running.", "de": "Derzeit läuft keine Stapelaufgabe."},
    "srvLocalOnly": {"pl": "Ta funkcja jest dostępna tylko w wersji desktopowej — na serwerze użyj podglądu w przeglądarce.", "en": "This action is only available in the desktop app — on the server use the browser preview.", "de": "Diese Aktion ist nur in der Desktop-App verfügbar — auf dem Server die Browser-Vorschau nutzen."},
}

# ── Masowe tłumaczenie brakujących wariantów językowych (admin) ──────────────
TRANSLATE_STATE = {
    "is_running": False, "done": False,
    "total": 0, "processed": 0, "translated": 0, "failed": 0, "error": ""
}
_translate_lock = threading.Lock()


def _fill_missing_langs(pl, en, de):
    """Uzupełnia brakujące warianty EN/DE/PL na bazie pierwszego dostępnego.
    Zwraca (pl, en, de, made, failed)."""
    cols = {"pl": (pl or "").strip(), "en": (en or "").strip(), "de": (de or "").strip()}
    src = next((l for l in ("pl", "en", "de") if cols[l]), None)
    made = failed = 0
    if not src:
        return cols["pl"], cols["en"], cols["de"], 0, 0
    for tgt in ("pl", "en", "de"):
        if tgt == src or cols[tgt]:
            continue
        tr = translate_text(cols[src], src, tgt)
        if tr:
            cols[tgt] = tr
            made += 1
        else:
            failed += 1
        time.sleep(0.15)
    return cols["pl"], cols["en"], cols["de"], made, failed


def _has_lang_gap(vals):
    has_any = any(v and str(v).strip() for v in vals)
    has_gap = any(not v or not str(v).strip() for v in vals)
    return has_any and has_gap


def _translate_missing_worker():
    conn = get_db_connection()
    try:
        tasks = []
        for r in conn.execute("""
            SELECT id, opisProblem, opisProblem_en, opisProblem_de,
                   opisNaprawa, opisNaprawa_en, opisNaprawa_de FROM records ORDER BY id
        """).fetchall():
            for base in ("opisProblem", "opisNaprawa"):
                vals = (r[base], r[base + "_en"], r[base + "_de"])
                if _has_lang_gap(vals):
                    tasks.append(("records", r["id"], base, vals))
        for s in conn.execute("""
            SELECT id, tytul, tytul_en, tytul_de, opis, opis_en, opis_de FROM solutions ORDER BY id
        """).fetchall():
            for base in ("tytul", "opis"):
                vals = (s[base], s[base + "_en"], s[base + "_de"])
                if _has_lang_gap(vals):
                    tasks.append(("solutions", s["id"], base, vals))

        TRANSLATE_STATE["total"] = len(tasks)
        for i, (table, row_id, base, vals) in enumerate(tasks):
            pl, en, de, made, failed = _fill_missing_langs(*vals)
            TRANSLATE_STATE["translated"] += made
            TRANSLATE_STATE["failed"] += failed
            if made:
                conn.execute(
                    f"UPDATE {table} SET {base}=?, {base}_en=?, {base}_de=?, updated_at=? WHERE id=?",
                    (pl, en, de, _dt.now().isoformat(timespec="seconds"), row_id))
                conn.commit()
            TRANSLATE_STATE["processed"] = i + 1
        checkpoint_wal(conn)
    except Exception as e:
        print(f"[TRANSLATE BATCH] Błąd: {e}")
        TRANSLATE_STATE["error"] = str(e)
    finally:
        conn.close()
        TRANSLATE_STATE["is_running"] = False
        TRANSLATE_STATE["done"] = True


def _app_lang():
    """Język UI z nagłówka X-App-Lang (domyślnie 'pl')."""
    try:
        lang = request.headers.get("X-App-Lang", "pl")
    except Exception:
        lang = "pl"
    return lang if lang in ("pl", "en", "de") else "pl"


def smsg(key, **kw):
    """Zwraca komunikat serwerowy w języku z nagłówka X-App-Lang (domyślnie PL)."""
    entry = SRV_MSG.get(key)
    if not entry:
        return key
    txt = entry.get(_app_lang()) or entry["pl"]
    return txt.format(**kw) if kw else txt

def send_reset_email(to_email: str, username: str, code: str) -> tuple[bool, str]:
    """Wysyła 6-cyfrowy kod resetu hasła przez SMTP."""
    smtp_cfg = CFG.get("SMTP", {})
    if not smtp_cfg.get("ENABLED"):
        return False, smsg("smtpDisabled")
    if not to_email or "@" not in to_email:
        return False, smsg("noEmail")

    server_host = smtp_cfg.get("SERVER", "")
    port = smtp_cfg.get("PORT", 587)
    user = smtp_cfg.get("USER", "")
    password = smtp_cfg.get("PASSWORD", "")
    sender_name = smtp_cfg.get("SENDER_NAME", "Rejestr Usterek")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = smsg("resetEmailSubject", v=code)
    msg["From"] = f"{sender_name} <{user}>"
    msg["To"] = to_email

    text_content = smsg("resetEmailBody", u=username, c=code)
    msg.attach(MIMEText(text_content, "plain", "utf-8"))

    try:
        if smtp_cfg.get("USE_TLS", True):
            server = smtplib.SMTP(server_host, port, timeout=10)
            server.ehlo()
            server.starttls()
            server.ehlo()
        else:
            server = smtplib.SMTP(server_host, port, timeout=10)

        if user and password:
            server.login(user, password)
        server.sendmail(user, [to_email], msg.as_string())
        server.quit()
        return True, smsg("codeSent")
    except Exception as e:
        return False, smsg("emailErr", v=str(e))

# ═══════════════════════════════════════════════════════════════════
# INICJALIZACJA BAZY DANYCH I MIGRACJE
# ═══════════════════════════════════════════════════════════════════
def init_db():
    conn = get_db_connection()
    cursor = conn.cursor()

    # Stan aplikacji per-baza (ostatio uruchomiona wersja itp.)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS app_state (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    # Brak klucza = świeża baza -> oznacz bieżącą wersję i epokę danych
    # jako widziane (odświeżanie po update ma sens tylko, gdy baza
    # przetrwała starszą epokę programu).
    if not cursor.execute(
            "SELECT value FROM app_state WHERE key='last_version'").fetchone():
        cursor.execute(
            "INSERT INTO app_state (key, value) VALUES ('last_version', ?)",
            (VERSION,))
        conn.commit()
    if not cursor.execute(
            "SELECT value FROM app_state WHERE key='data_version'").fetchone():
        # Świeża instalacja (brak wygenerowanych danych Zuken = nie ma
        # czego odświeżać) -> od razu bieżąca epoka. Stara baza z danymi
        # bez data_version zostaje na 0 -> update wymusi odświeżenie.
        try:
            _has_data = cursor.execute(
                "SELECT 1 FROM zuken_ps_summaries LIMIT 1").fetchone() \
                is not None
        except sqlite3.OperationalError:
            _has_data = False
        if not _has_data:
            cursor.execute(
                "INSERT INTO app_state (key, value)"
                " VALUES ('data_version', ?)", (str(DATA_VERSION),))
            conn.commit()

    # 1. Tabela rekordów usterek
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS records (
            id TEXT PRIMARY KEY,
            created TEXT NOT NULL,
            klient TEXT NOT NULL,
            model TEXT NOT NULL,
            projekt TEXT NOT NULL,
            vin TEXT,
            typ TEXT NOT NULL,
            element TEXT,
            opisProblem TEXT NOT NULL,
            opisNaprawa TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            created_by TEXT,
            fixed_by TEXT,
            fixed_at TEXT,
            opisProblem_en TEXT,
            opisNaprawa_en TEXT,
            opisProblem_de TEXT,
            opisNaprawa_de TEXT
        )
    """)

    # Sprawdzenie czy istnieją nowe kolumny w starych bazach (migracja w locie)
    cursor.execute("PRAGMA table_info(records)")
    columns = [col["name"] for col in cursor.fetchall()]
    if "created_by" not in columns:
        cursor.execute("ALTER TABLE records ADD COLUMN created_by TEXT")
    if "fixed_by" not in columns:
        cursor.execute("ALTER TABLE records ADD COLUMN fixed_by TEXT")
    if "fixed_at" not in columns:
        cursor.execute("ALTER TABLE records ADD COLUMN fixed_at TEXT")
    if "opisProblem_en" not in columns:
        cursor.execute("ALTER TABLE records ADD COLUMN opisProblem_en TEXT")
    if "opisNaprawa_en" not in columns:
        cursor.execute("ALTER TABLE records ADD COLUMN opisNaprawa_en TEXT")
    if "opisProblem_de" not in columns:
        cursor.execute("ALTER TABLE records ADD COLUMN opisProblem_de TEXT")
    if "opisNaprawa_de" not in columns:
        cursor.execute("ALTER TABLE records ADD COLUMN opisNaprawa_de TEXT")
    if "updated_at" not in columns:
        cursor.execute("ALTER TABLE records ADD COLUMN updated_at TEXT")
        cursor.execute("UPDATE records SET updated_at = created WHERE updated_at IS NULL")

    # 2. Tabela słowników
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS lists (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)

    # 3. Tabela zdjęć
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS photos (
            id TEXT PRIMARY KEY,
            record_id TEXT NOT NULL,
            filename TEXT NOT NULL,
            data BLOB NOT NULL,
            created TEXT NOT NULL
        )
    """)

    # 4. Tabela dokumentów
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS documents (
            id TEXT PRIMARY KEY,
            record_id TEXT NOT NULL,
            filename TEXT NOT NULL,
            filesize INTEGER NOT NULL DEFAULT 0,
            data BLOB NOT NULL,
            created TEXT NOT NULL
        )
    """)

    # 5. Tabela użytkowników
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            salt TEXT NOT NULL,
            full_name TEXT NOT NULL,
            email TEXT,
            phone TEXT,
            role TEXT NOT NULL DEFAULT 'technik',
            is_active INTEGER NOT NULL DEFAULT 1,
            must_change_password INTEGER NOT NULL DEFAULT 0,
            is_dev INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
    """)

    # 6. Tabela tokenów sesji
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS auth_tokens (
            token TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )
    """)

    # 7. Tabela kodów resetu hasła
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS password_reset_codes (
            code TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )
    """)

    # 8. Warianty rozwiązań usterki
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS solutions (
            id TEXT PRIMARY KEY,
            record_id TEXT NOT NULL,
            numer INTEGER NOT NULL DEFAULT 1,
            tytul TEXT NOT NULL,
            opis TEXT,
            created_by TEXT,
            created TEXT NOT NULL,
            tytul_en TEXT,
            opis_en TEXT,
            tytul_de TEXT,
            opis_de TEXT,
            FOREIGN KEY (record_id) REFERENCES records(id)
        )
    """)

    cursor.execute("PRAGMA table_info(solutions)")
    sol_columns = [col["name"] for col in cursor.fetchall()]
    if "tytul_en" not in sol_columns:
        cursor.execute("ALTER TABLE solutions ADD COLUMN tytul_en TEXT")
    if "opis_en" not in sol_columns:
        cursor.execute("ALTER TABLE solutions ADD COLUMN opis_en TEXT")
    if "tytul_de" not in sol_columns:
        cursor.execute("ALTER TABLE solutions ADD COLUMN tytul_de TEXT")
    if "opis_de" not in sol_columns:
        cursor.execute("ALTER TABLE solutions ADD COLUMN opis_de TEXT")
    if "updated_at" not in sol_columns:
        cursor.execute("ALTER TABLE solutions ADD COLUMN updated_at TEXT")
        cursor.execute("UPDATE solutions SET updated_at = created WHERE updated_at IS NULL")

    # 8b. Listy usterek egzemplarzy pojazdów (np. PS011871-236):
    # powiązanie usterka ↔ ambulans. Jedna usterka może dotyczyć wielu
    # egzemplarzy; stan naprawy i uwagi są per egzemplarz.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS defect_units (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            record_id TEXT NOT NULL,
            unit_code TEXT NOT NULL,
            solution_id TEXT DEFAULT '',
            scope TEXT DEFAULT 'unit',
            range_from TEXT DEFAULT '',
            range_to TEXT DEFAULT '',
            repaired_units TEXT DEFAULT '',
            note TEXT DEFAULT '',
            repaired_at TEXT DEFAULT '',
            repaired_by TEXT DEFAULT '',
            created TEXT,
            created_by TEXT
        )
    """)
    # Migracja: rozszerzenie o wariant naprawy (solution_id) i serie
    # (scope='range' z zakresem egzemplarzy). Stary UNIQUE(record_id,
    # unit_code) blokowal drugi wpis tej samej usterki na liscie —
    # teraz deduplikacja jest w endpointach (rekord+egzemplarz+wariant).
    _du_cols = {r[1] for r in cursor.execute("PRAGMA table_info(defect_units)")}
    if _du_cols and "solution_id" not in _du_cols:
        cursor.execute("ALTER TABLE defect_units RENAME TO defect_units_old")
        cursor.execute("""
            CREATE TABLE defect_units (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_id TEXT NOT NULL,
                unit_code TEXT NOT NULL,
                solution_id TEXT DEFAULT '',
                scope TEXT DEFAULT 'unit',
                range_from TEXT DEFAULT '',
                range_to TEXT DEFAULT '',
                repaired_units TEXT DEFAULT '',
                note TEXT DEFAULT '',
                repaired_at TEXT DEFAULT '',
                repaired_by TEXT DEFAULT '',
                created TEXT,
                created_by TEXT
            )
        """)
        cursor.execute("""
            INSERT INTO defect_units
                (id, record_id, unit_code, solution_id, scope, range_from,
                 range_to, repaired_units, note, repaired_at, repaired_by,
                 created, created_by)
            SELECT id, record_id, unit_code, '', 'unit', '', '', '',
                   note, repaired_at, '', created, created_by
            FROM defect_units_old
        """)
        cursor.execute("DROP TABLE defect_units_old")
    else:
        _du_cols = {r[1] for r in cursor.execute(
            "PRAGMA table_info(defect_units)")}
        if "repaired_by" not in _du_cols:
            cursor.execute(
                "ALTER TABLE defect_units ADD COLUMN repaired_by TEXT DEFAULT ''")

    # 9. Zdjęcia przypisane do wariantu rozwiązania
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS solution_photos (
            id TEXT PRIMARY KEY,
            solution_id TEXT NOT NULL,
            filename TEXT NOT NULL,
            data BLOB NOT NULL,
            created TEXT NOT NULL,
            FOREIGN KEY (solution_id) REFERENCES solutions(id)
        )
    """)

    # 10. Dokumenty przypisane do wariantu rozwiązania
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS solution_documents (
            id TEXT PRIMARY KEY,
            solution_id TEXT NOT NULL,
            filename TEXT NOT NULL,
            filesize INTEGER NOT NULL DEFAULT 0,
            data BLOB NOT NULL,
            created TEXT NOT NULL,
            FOREIGN KEY (solution_id) REFERENCES solutions(id)
        )
    """)

    # 11. Rejestr usunięć (tombstone) — potrzebny do scalania baz między komputerami,
    # żeby rekord skasowany na jednym PC nie „wskrósł" po synchronizacji z drugim.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sync_tombstones (
            table_name TEXT NOT NULL,
            row_id TEXT NOT NULL,
            deleted_at TEXT NOT NULL,
            PRIMARY KEY (table_name, row_id)
        )
    """)

    # 12. Pinouty złączy wprowadzone ręcznie — klucz: nr artykułu z BOM.
    # pins_map: JSON row-major z etykietą pinu w każdej komórce ('' = puste
    # gniazdo), gender: 'F' zatrzask u góry / 'M' obudowa obrócona o 180°.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS zuken_conn_pinouts (
            article TEXT PRIMARY KEY,
            rows INTEGER NOT NULL,
            cols INTEGER NOT NULL,
            gender TEXT DEFAULT 'F',
            pins_map TEXT NOT NULL,
            note TEXT DEFAULT '',
            updated_at TEXT
        )
    """)

    # Migracja: przenieś opisNaprawa do tabeli solutions jako "Wariant 1"
    # oraz przypisz pierwsze zdjęcie do usterki, a kolejne zdjęcia (od 2 wzwyż) do Wariantu 1
    # (tylko dla rekordów które mają opis naprawy, a nie mają jeszcze żadnych wariantów)
    cursor.execute("""
        SELECT r.id, r.opisNaprawa, r.fixed_by, r.fixed_at
        FROM records r
        WHERE r.opisNaprawa IS NOT NULL AND r.opisNaprawa != ''
          AND NOT EXISTS (SELECT 1 FROM solutions s WHERE s.record_id = r.id)
    """)
    to_migrate = cursor.fetchall()
    migrated_photos_count = 0
    for row in to_migrate:
        sol_id = str(_uuid.uuid4())
        cursor.execute("""
            INSERT INTO solutions (id, record_id, numer, tytul, opis, created_by, created)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            sol_id,
            row["id"],
            1,
            "Wariant 1",
            row["opisNaprawa"],
            row["fixed_by"] or "",
            row["fixed_at"] or _dt.now().isoformat(timespec="seconds")
        ))

        # Migracja zdjęć: 1. zdjęcie zostaje w 'photos' (opis problemu),
        # a zdjęcia 2..N trafiają do 'solution_photos' (Wariant 1)
        cursor.execute("""
            SELECT id, filename, data, created
            FROM photos
            WHERE record_id = ?
            ORDER BY created ASC, id ASC
        """, (row["id"],))
        rec_photos = cursor.fetchall()
        if len(rec_photos) > 1:
            for p in rec_photos[1:]:
                cursor.execute("""
                    INSERT INTO solution_photos (id, solution_id, filename, data, created)
                    VALUES (?, ?, ?, ?, ?)
                """, (
                    p["id"],
                    sol_id,
                    p["filename"],
                    p["data"],
                    p["created"]
                ))
                cursor.execute("DELETE FROM photos WHERE id = ?", (p["id"],))
                migrated_photos_count += 1

    if to_migrate:
        print(f"[MIGRATION] Zmigrowano opisNaprawa do tabeli solutions: {len(to_migrate)} rekordów, przeniesiono {migrated_photos_count} zdjęć do wariantów.")

    # Migracja dokumentów: przenieś istniejące dokumenty z tabeli 'documents' do 'solution_documents' (Wariant 1)
    cursor.execute("SELECT id, record_id, filename, filesize, data, created FROM documents")
    docs_to_migrate = cursor.fetchall()
    migrated_docs_count = 0
    for doc in docs_to_migrate:
        cursor.execute("SELECT id FROM solutions WHERE record_id = ? ORDER BY numer ASC LIMIT 1", (doc["record_id"],))
        sol_row = cursor.fetchone()
        if sol_row:
            cursor.execute("""
                INSERT OR REPLACE INTO solution_documents (id, solution_id, filename, filesize, data, created)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (doc["id"], sol_row["id"], doc["filename"], doc["filesize"], doc["data"], doc["created"]))
            cursor.execute("DELETE FROM documents WHERE id = ?", (doc["id"],))
            migrated_docs_count += 1
    if migrated_docs_count > 0:
        print(f"[MIGRATION] Przeniesiono {migrated_docs_count} dokumentów z usterki do 'solution_documents' (Wariant 1).")

    # Migracja: Uzupełnienie autorów wariantów (solutions.created_by) z pola records.fixed_by
    # Osoby wpisane w usterce jako 'Naprawił' stają się autorami przypisanych do danej usterki wariantów (jeśli brak autora).
    cursor.execute("""
        UPDATE solutions
        SET created_by = (
            SELECT TRIM(r.fixed_by) FROM records r WHERE r.id = solutions.record_id
        ),
        created = COALESCE(
            (SELECT NULLIF(TRIM(r.fixed_at), '') FROM records r WHERE r.id = solutions.record_id),
            solutions.created
        )
        WHERE (created_by IS NULL OR TRIM(created_by) = '' OR TRIM(created_by) = 'Technik')
          AND EXISTS (
            SELECT 1 FROM records r
            WHERE r.id = solutions.record_id
              AND r.fixed_by IS NOT NULL
              AND TRIM(r.fixed_by) != ''
        )
    """)

    # Dla wariantów, których usterka nie miała wypełnionego fixed_by, uzupełnij z records.created_by jeśli brak
    cursor.execute("""
        UPDATE solutions
        SET created_by = (
            SELECT COALESCE(NULLIF(TRIM(r.created_by), ''), 'Adam Łukasik')
            FROM records r WHERE r.id = solutions.record_id
        )
        WHERE (created_by IS NULL OR TRIM(created_by) = '' OR TRIM(created_by) = 'Technik')
          AND EXISTS (
            SELECT 1 FROM records r WHERE r.id = solutions.record_id
          )
    """)

    # Migracja kolumn w tabeli users
    cursor.execute("PRAGMA table_info(users)")
    u_cols = [c["name"] for c in cursor.fetchall()]
    if "email" not in u_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN email TEXT")
    if "phone" not in u_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN phone TEXT")
    if "must_change_password" not in u_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")
    if "is_dev" not in u_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN is_dev INTEGER NOT NULL DEFAULT 0")

    # Flagi deweloperskie z config.json (DEV_USERS: [login,...]) — jedyny
    # sposób nadania is_dev poza UI deva; admin nie może nadać sobie deva.
    dev_users = [str(x).strip().lower() for x in (CFG.get("DEV_USERS") or []) if str(x).strip()]
    if dev_users:
        cursor.execute(
            f"UPDATE users SET is_dev = 1 WHERE LOWER(username) IN ({','.join('?' * len(dev_users))})",
            dev_users)

    # Bootstrap domyślnego administratora jeśli brak użytkowników
    cursor.execute("SELECT COUNT(*) as count FROM users")
    if cursor.fetchone()["count"] == 0:
        admin_id = str(_uuid.uuid4())
        pw_hash, salt = hash_password("admin123")
        cursor.execute("""
            INSERT INTO users (id, username, password_hash, salt, full_name, email, role, is_active, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            admin_id,
            "admin",
            pw_hash,
            salt,
            "Administrator Główny",
            "",
            "admin",
            1,
            _dt.now().isoformat(timespec="seconds")
        ))
        print("[AUTH] Utworzono początkowe konto administratora (login: admin, hasło: admin123)")

    conn.commit()
    conn.close()

    # Inicjalizacja bazy i słownika Zuken E3
    try:
        zuken_service.init_zuken_tables()
        schema_audit.init_audit_tables()
    except Exception as e:
        print(f"[ZUKEN] Błąd inicjalizacji tabel Zuken: {e}")

    # System Zgłoszeń (tickety) — tabele + migracja kolumn users
    try:
        tickets_service.init_tickets_tables()
    except Exception as e:
        print(f"[TICKETS] Błąd inicjalizacji tabel zgłoszeń: {e}")

    # Migracje danych dostarczane z kodem (migrations/*.sql w paczce aktualizacji)
    try:
        _run_migrations()
    except Exception as e:
        print(f"[MIGRACJA] Błąd uruchamiania migracji: {e}")

    # Synchronizacja przyrostowa: log zmian + wyzwalacze (idempotentnie)
    try:
        sync_service.install()
    except Exception as e:
        print(f"[SYNC] Błąd instalacji logu synchronizacji: {e}")

    # Automatyczna kopia zapasowa bazy przy starcie (w tle, z rotacją)
    if CFG.get("AUTO_BACKUP_ENABLED", True):
        try:
            import backup_service
            backup_service.configure(DB_PATH, CFG, DATA_DIR)
            threading.Thread(
                target=backup_service.auto_backup_if_due,
                daemon=True, name="AutoBackupOnStart"
            ).start()
        except Exception as e:
            print(f"[BACKUP] Błąd uruchamiania auto-backupu: {e}")

# ═══════════════════════════════════════════════════════════════════
# ENDPOINTY AUTORYZACJI I PROFILU
# ═══════════════════════════════════════════════════════════════════

@app.route("/")
def index():
    resp = send_from_directory(STATIC_DIR, "rejestr_usterek.html")
    resp.headers["Cache-Control"] = "no-cache"
    return resp

@app.route("/translations.js")
def translations_js():
    resp = send_from_directory(STATIC_DIR, "translations.js")
    resp.headers["Cache-Control"] = "no-cache"
    return resp

@app.route("/tickets.js")
def tickets_js():
    resp = send_from_directory(STATIC_DIR, "tickets.js")
    resp.headers["Cache-Control"] = "no-cache"
    return resp

def _app_state_get(key, default=""):
    try:
        r = get_db_connection().execute(
            "SELECT value FROM app_state WHERE key=?", (key,)).fetchone()
        return r[0] if r else default
    except Exception:
        return default


def _app_state_set(key, value):
    conn = get_db_connection()
    conn.execute(
        "INSERT INTO app_state (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)))
    conn.commit()
    conn.close()


@app.route("/api/version")
def api_version():
    try:
        dv = int(_app_state_get("data_version") or 0)
    except (TypeError, ValueError):
        dv = 0
    return jsonify({
        "version": VERSION,
        "data_refresh_needed": dv < DATA_VERSION,
        "serverMode": _is_server_mode(),
    })


# Moduły wymagane przez backend — ich cichy brak w paczce Nuitka (importy
# w try/except) powodował „niepełne" aktualizacje (incydent: pypdf ≤2.2.0).
# Lista = biblioteki faktycznie importowane w kodzie (requests/flask_cors
# z requirements.txt są nieużywane — HTTP idzie przez urllib).
SELF_CHECK_MODULES = ("flask", "waitress", "PIL", "pypdf",
                      "pypdfium2", "extract_msg")


def runtime_deps_status(extra_modules=()):
    """Stan importów wymaganych bibliotek — diagnostyka kompletności paczki."""
    mods = {}
    for name in SELF_CHECK_MODULES + tuple(extra_modules):
        try:
            __import__(name)
            mods[name] = True
        except Exception:
            mods[name] = False
    return {"version": VERSION, "ok": all(mods.values()), "modules": mods}


@app.route("/api/selfcheck")
def api_selfcheck():
    return jsonify(runtime_deps_status())


# ═══════════════════════════════════════════════════════════════════
# AKTUALIZACJE — paczki z udziału SMB / HTTP, podmiana app/ przez Updater.exe
# ═══════════════════════════════════════════════════════════════════

def _update_share():
    return (CFG.get("UPDATE_SHARE") or os.environ.get("RU_UPDATE_SHARE") or "").strip()


def _update_pkg_root():
    """Katalog pakietu (nadrzędny app/) — ustawiany przez launcher w buildzie Nuitka."""
    return os.environ.get("RU_PKG_DIR") or ""


def _update_dir():
    d = os.path.join(DATA_DIR, "updates")
    os.makedirs(d, exist_ok=True)
    return d


def _ver_tuple(v):
    parts = [int(x) for x in re.findall(r"\d+", str(v or ""))[:4]]
    return tuple(parts + [0] * (4 - len(parts)))


def _update_manifest():
    """Wczytuje latest.json z udziału SMB albo URL http(s). None gdy nieosiągalny."""
    share = _update_share()
    if not share:
        return None
    try:
        if share.lower().startswith(("http://", "https://")):
            with urllib.request.urlopen(
                    share.rstrip("/") + "/latest.json", timeout=5) as r:
                return json.loads(r.read().decode("utf-8"))
        path = os.path.join(share, "latest.json")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        return None
    return None


@app.route("/api/update/check")
def api_update_check():
    share = _update_share()
    man = _update_manifest()
    res = {
        "enabled": bool(share),
        "compiled": bool(_update_pkg_root()),
        "reachable": man is not None,
        "current": VERSION,
        "available": False,
    }
    if man and man.get("version"):
        res["available"] = _ver_tuple(man["version"]) > _ver_tuple(VERSION)
        res["version"] = man["version"]
        res["notes"] = man.get("notes", "")
        res["size"] = man.get("size")
        res["released"] = man.get("released", "")
    return jsonify(res)


@app.route("/api/update/apply", methods=["POST"])
def api_update_apply():
    """Pobiera paczkę, weryfikuje, podmienia Updater.exe i uruchamia go —
    proces kończy się zaraz po odpowiedzi, a Updater.exe dokonuje podmiany app/."""
    pkg_root = _update_pkg_root()
    if not pkg_root or not os.path.isdir(pkg_root):
        return jsonify({"status": "error",
                        "message": "Aktualizacje dostępne tylko w wersji zainstalowanej"}), 400
    share = _update_share()
    man = _update_manifest()
    if not share or not man or not man.get("file"):
        return jsonify({"status": "error", "message": "Brak manifestu aktualizacji"}), 400
    if _ver_tuple(man["version"]) <= _ver_tuple(VERSION):
        return jsonify({"status": "error", "message": "Brak nowszej wersji"}), 400

    upd = _update_dir()
    zip_path = os.path.join(upd, os.path.basename(man["file"]))
    try:
        if share.lower().startswith(("http://", "https://")):
            urllib.request.urlretrieve(share.rstrip("/") + "/" + man["file"], zip_path)
        else:
            shutil.copy2(os.path.join(share, man["file"]), zip_path)
    except Exception as e:
        return jsonify({"status": "error", "message": f"Pobieranie nie powiodło się: {e}"}), 500

    if man.get("sha256"):
        h = hashlib.sha256()
        with open(zip_path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        if h.hexdigest() != man["sha256"]:
            try:
                os.remove(zip_path)
            except Exception:
                pass
            return jsonify({"status": "error",
                            "message": "Niezgodna suma kontrolna paczki"}), 500

    pkg_dir = os.path.join(upd, "pkg")
    if os.path.isdir(pkg_dir):
        shutil.rmtree(pkg_dir, ignore_errors=True)
    try:
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(pkg_dir)
    except Exception as e:
        return jsonify({"status": "error", "message": f"Rozpakowanie nie powiodło się: {e}"}), 500

    # Podmień Updater.exe z paczki — w tej chwili nie działa, więc można nadpisać.
    src_upd = os.path.join(pkg_dir, "RejestrUsterek", "Updater.exe")
    if os.path.exists(src_upd):
        try:
            shutil.copy2(src_upd, os.path.join(pkg_root, "Updater.exe"))
        except Exception:
            pass

    updater_exe = os.path.join(pkg_root, "Updater.exe")
    app_dir = os.path.join(pkg_root, "app")
    exe_path = os.path.join(app_dir, "RejestrUsterek.exe")
    if not os.path.exists(updater_exe):
        return jsonify({"status": "error", "message": "Brak Updater.exe w pakiecie"}), 500

    _flags = (getattr(subprocess, "DETACHED_PROCESS", 0)
              | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    subprocess.Popen(
        [updater_exe, pkg_dir, app_dir, exe_path, str(os.getpid())],
        creationflags=_flags, close_fds=True)
    threading.Timer(0.8, os._exit, args=(0,)).start()
    return jsonify({"status": "ok", "restarting": True, "version": man["version"]})


def _is_server_mode():
    return os.environ.get("RU_SERVER") == "1"


# ── System Zgłoszeń: gardy uprawnień ────────────────────────────────────────

def _require_server_mode():
    """System Zgłoszeń działa wyłącznie na serwerze centralnym."""
    return _is_server_mode()


def _require_ticket_admin(user):
    return bool(user and user.get("is_ticket_admin"))


# Ścieżki dostępne dla roli 'operator' (tylko System Zgłoszeń + konto).
_OPERATOR_ALLOWED_PREFIXES = (
    "/api/auth/",
    "/api/tickets",
    "/api/ticket-photos",
    "/api/ticket-documents",
    "/api/departments",
    "/api/users/list",
    "/api/user-settings",
    "/api/version",
    "/api/translate",
)

_OPERATOR_ALLOWED_EXACT = (
    "/", "/translations.js", "/tickets.js", "/favicon.ico",
    "/api/version", "/api/selfcheck",
)


@app.before_request
def _operator_guard():
    """Rola 'operator' ma dostęp wyłącznie do Systemu Zgłoszeń — whitelist ścieżek."""
    path = request.path
    # Zasoby statyczne zawsze dostępne (frontend musi się załadować)
    if path in _OPERATOR_ALLOWED_EXACT or path.startswith("/static/"):
        return None
    if request.method == "GET" and path == "/api/lists":
        return None
    user = get_current_user()
    if not user or user.get("role") != "operator":
        return None
    for prefix in _OPERATOR_ALLOWED_PREFIXES:
        if path.startswith(prefix):
            return None
    return jsonify({"error": smsg("operatorForbidden")}), 403


def _server_zip_prefix(names):
    """Zwraca prefiks katalogu głównego w ZIP-ie (''/'folder/') albo None gdy brak app.py."""
    names = [n for n in names if not n.endswith("/")]
    for n in names:
        parts = n.split("/")
        if parts[-1] == "app.py" and len(parts) <= 2:
            return "/".join(parts[:-1]) + ("/" if len(parts) == 2 else "")
    return None


@app.route("/api/server-update/info")
def api_server_update_info():
    return jsonify({"serverMode": _is_server_mode(), "current": VERSION})


@app.route("/api/server-update", methods=["POST"])
def api_server_update():
    """Admin wgrywa ZIP z nowym kodem serwera: walidacja, kopia starego kodu do
    data/code_backup/, rozpakowanie nad STATIC_DIR (bez data/), restart procesu
    (Docker restart: unless-stopped podnosi go z nowym kodem)."""
    user = get_current_user()
    if not user or user.get("role") != "admin":
        return jsonify({"error": smsg("adminRequired")}), 403
    if not _is_server_mode():
        return jsonify({"status": "error",
                        "message": "Dostępne tylko w trybie serwera"}), 400
    f = request.files.get("file")
    if not f:
        return jsonify({"status": "error", "message": "Brak pliku"}), 400

    upd = _update_dir()
    zip_path = os.path.join(upd, "server_upload.zip")
    f.save(zip_path)
    try:
        with zipfile.ZipFile(zip_path) as z:
            prefix = _server_zip_prefix(z.namelist())
            if prefix is None:
                return jsonify({"status": "error", "message": "ZIP nie zawiera app.py"}), 400
            code = z.read(prefix + "app.py").decode("utf-8")
            try:
                compile(code, "app.py", "exec")
            except SyntaxError as e:
                return jsonify({"status": "error", "message": f"Błąd składni w app.py: {e}"}), 400
            m = re.search(r'VERSION\s*=\s*"([^"]+)"', code)
            new_ver = m.group(1) if m else "?"
            members = []
            for info in z.infolist():
                if info.is_dir() or not info.filename.startswith(prefix):
                    continue
                rel = info.filename[len(prefix):]
                top = rel.split("/")[0]
                if (not rel or rel.startswith(("/", "\\")) or ".." in rel.split("/")
                        or ":" in rel or top in ("data", ".git")):
                    continue
                members.append((info, rel))

            static = os.path.realpath(STATIC_DIR)
            bak = os.path.join(DATA_DIR, "code_backup", VERSION)
            if os.path.isdir(bak):
                shutil.rmtree(bak, ignore_errors=True)
            for _, rel in members:
                src = os.path.join(static, rel)
                if os.path.isfile(src):
                    dst = os.path.join(bak, rel)
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copy2(src, dst)
            for info, rel in members:
                dst = os.path.realpath(os.path.join(static, rel))
                if not dst.startswith(static):
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with z.open(info) as sf, open(dst, "wb") as df:
                    shutil.copyfileobj(sf, df)
    except zipfile.BadZipFile:
        return jsonify({"status": "error", "message": "Uszkodzony plik ZIP"}), 400
    finally:
        try:
            os.remove(zip_path)
        except Exception:
            pass
    threading.Timer(1.0, os._exit, args=(0,)).start()
    return jsonify({"status": "ok", "restarting": True,
                    "version": new_ver, "files": len(members)})


@app.route("/api/update/status")
def api_update_status():
    """Status ostatniej aktualizacji — czytany raz po restarcie (plik kasowany)."""
    p = os.path.join(_update_dir(), "update_status.json")
    if not os.path.exists(p):
        return jsonify({})
    try:
        with open(p, "r", encoding="utf-8") as f:
            st = json.load(f)
        os.remove(p)
        return jsonify(st)
    except Exception:
        return jsonify({})


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _kb_sync_enabled():
    """Czy synchronizacja plików Bazy wiedzy przez API serwera jest dozwolona
    na tym stanowisku. False w instalacjach chmurowych (SYNC.KB_ENABLED=false
    w config/secrets) — Baza wiedzy zostaje wyłącznie na lokalnych maszynach.
    Tryb SMB (pobieranie z firmowego udziału) nie jest objęty blokadą, bo nie
    wysyła plików na zewnątrz."""
    sync_cfg = CFG.get("SYNC")
    if isinstance(sync_cfg, dict) and sync_cfg.get("KB_ENABLED") is False:
        return False
    return True


def _kb_hub_disabled():
    """Serwerowa blokada hubu Bazy wiedzy (instalacje chmurowe): pliki KB
    fizycznie nie trafiają na ten serwer, nawet od źle skonfigurowanego klienta."""
    return os.environ.get("RU_KB_HUB_DISABLED", "").strip().lower() in ("1", "true", "yes")


def _kb_hub_target():
    rel = kb_sync_service.safe_rel_path(request.args.get("path"))
    if not rel:
        return None, None
    return rel, kb_sync_service.kb_join(zuken_service.BAZA_WIEDZY_DIR, rel)


@app.route("/api/kb/hub/manifest", methods=["GET"])
def api_kb_hub_manifest():
    if _kb_hub_disabled():
        return jsonify({"error": smsg("kbHubDisabled")}), 403
    if not _admin_required():
        return jsonify({"error": smsg("adminRequired")}), 403
    root = zuken_service.BAZA_WIEDZY_DIR
    os.makedirs(root, exist_ok=True)
    cache_path = os.path.join(DATA_DIR, ".kb_manifest_cache.json")
    cache = kb_sync_service.load_json(cache_path, {})
    files = kb_sync_service.scan_kb(root, cache=cache)
    try:
        kb_sync_service.save_json(cache_path, files)
    except Exception:
        pass
    return jsonify({"version": 1, "generated": _dt.now().isoformat(timespec="seconds"),
                    "files": files})


@app.route("/api/kb/hub/file", methods=["GET", "PUT", "DELETE"])
def api_kb_hub_file():
    if _kb_hub_disabled():
        return jsonify({"error": smsg("kbHubDisabled")}), 403
    if not _admin_required():
        return jsonify({"error": smsg("adminRequired")}), 403
    rel, full = _kb_hub_target()
    if not rel or not full:
        return jsonify({"error": "bad path"}), 400

    if request.method == "GET":
        if not os.path.isfile(full):
            return jsonify({"error": smsg("notFound")}), 404
        return send_from_directory(os.path.dirname(full), os.path.basename(full), as_attachment=True)

    if request.method == "DELETE":
        if not os.path.isfile(full):
            return jsonify({"error": smsg("notFound")}), 404
        batch = _dt.now().strftime("%Y%m%d_%H%M%S_%f")
        dst = os.path.join(DATA_DIR, ".kb_removed", batch, *rel.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(full, dst)
        return jsonify({"status": "ok", "removed": rel})

    os.makedirs(os.path.dirname(full), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ruupload-", dir=os.path.dirname(full))
    size = 0
    h = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = request.stream.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
                h.update(chunk)
                size += len(chunk)
        expected_hash = (request.headers.get("X-KB-SHA256") or "").lower()
        expected_size = int(request.headers.get("X-KB-Size") or size)
        if expected_hash and h.hexdigest() != expected_hash:
            raise ValueError("niezgodna suma kontrolna")
        if size != expected_size:
            raise ValueError("niezgodny rozmiar")
        os.replace(tmp, full)
        try:
            mtime = float(request.headers.get("X-KB-MTIME") or 0)
            if mtime > 0:
                os.utime(full, (mtime, mtime))
        except (TypeError, ValueError, OSError):
            pass
    except ValueError as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return jsonify({"error": str(e)}), 500
    return jsonify({"status": "ok", "path": rel, "size": size, "sha256": h.hexdigest()})


_KB_PROC_LOCK = threading.Lock()
_KB_PROC_STATE = {"running": False, "started": "", "finished": "", "current": "",
                  "ps": [], "components": False, "results": {}, "error": ""}


def _proc_summary(res):
    return {"status": res.get("status", ""), "results": len(res.get("results") or []),
            "message": res.get("message") or ""}


def _kb_process_worker(ps_list, components, lang):
    results = {}
    error = ""
    try:
        for ps in ps_list:
            with _KB_PROC_LOCK:
                _KB_PROC_STATE["current"] = ps
            try:
                results[ps] = _proc_summary(zuken_service.process_ps_knowledge_base(ps, lang=lang))
            except Exception as e:
                results[ps] = {"status": "error", "results": 0, "message": str(e)[:500]}
        if components:
            with _KB_PROC_LOCK:
                _KB_PROC_STATE["current"] = "Komponenty"
            try:
                results["Komponenty"] = _proc_summary(zuken_service.sync_components_knowledge_base(lang=lang))
            except Exception as e:
                results["Komponenty"] = {"status": "error", "results": 0, "message": str(e)[:500]}
    except Exception as e:
        error = str(e)[:500]
    finally:
        with _KB_PROC_LOCK:
            _KB_PROC_STATE.update({"running": False, "finished": _dt.now().isoformat(timespec="seconds"),
                                   "current": "", "results": results, "error": error})


def _start_kb_processing(ps_list, components=False, lang="pl"):
    with _KB_PROC_LOCK:
        if _KB_PROC_STATE.get("running"):
            out = dict(_KB_PROC_STATE)
            out["already_running"] = True
            return out
        _KB_PROC_STATE.update({"running": True, "started": _dt.now().isoformat(timespec="seconds"),
                               "finished": "", "current": "", "ps": list(ps_list),
                               "components": bool(components), "results": {}, "error": ""})
    threading.Thread(target=_kb_process_worker, args=(list(ps_list), bool(components), lang), daemon=True).start()
    with _KB_PROC_LOCK:
        return dict(_KB_PROC_STATE)


@app.route("/api/kb/hub/process", methods=["POST"])
def api_kb_hub_process():
    if _kb_hub_disabled():
        return jsonify({"error": smsg("kbHubDisabled")}), 403
    if not _admin_required():
        return jsonify({"error": smsg("adminRequired")}), 403
    data = request.get_json(silent=True) or {}
    ps_list = []
    for item in list(data.get("ps") or [])[:80]:
        ps = str(item or "").strip().upper()
        if _valid_ps_code(ps) and ps not in ps_list:
            ps_list.append(ps)
    components = bool(data.get("components"))
    if not ps_list and not components:
        return jsonify({"error": "empty process scope"}), 400
    return jsonify(_start_kb_processing(ps_list, components, lang=_app_lang()))


@app.route("/api/kb/hub/process/status", methods=["GET"])
def api_kb_hub_process_status():
    if not _admin_required():
        return jsonify({"error": smsg("adminRequired")}), 403
    with _KB_PROC_LOCK:
        return jsonify(dict(_KB_PROC_STATE))


@app.route("/api/kb-sync", methods=["POST"])
def api_kb_sync():
    """Delta-synchronizacja Bazy wiedzy z udziału aktualizacji.

    <UPDATE_SHARE>/../kb_manifest.json opisuje pliki w <UPDATE_SHARE>/../kb/.
    Lokalny stan hashy w DATA_DIR/.kb_sync_state.json pozwala pominąć liczenie
    sha256 dla plików już zsynchronizowanych (Baza wiedzy ma setki MB).
    Usunięte pliki przenoszone do DATA_DIR/.kb_removed/ zamiast kasowania.
    """
    data = request.get_json(silent=True) or {}
    sync_cfg = CFG.get("SYNC") or {}
    sync_url = (data.get("url") or sync_cfg.get("URL") or "").strip()
    if sync_url:
        if not _kb_sync_enabled():
            return jsonify({"status": "disabled", "message": smsg("kbSyncDisabled")})
        admin = _admin_required()
        if not admin:
            return jsonify({"error": smsg("adminRequired")}), 403
        auth = _server_sync_auth(data, admin)
        if auth.get("error"):
            return jsonify({"error": auth["error"]}), auth["status"]
        try:
            kb = kb_sync_service.sync_with_server(
                auth["url"], auth["username"], auth["password"],
                zuken_service.BAZA_WIEDZY_DIR, DATA_DIR, process=True, token=auth["token"])
            if kb.get("pulled_ps") or kb.get("pulled_components"):
                kb["local_processing"] = _start_kb_processing(
                    kb.get("pulled_ps") or [], kb.get("pulled_components"), lang=_app_lang())
            return jsonify({
                "status": kb.get("status", "ok"), "copied": kb.get("downloaded", 0),
                "skipped": kb.get("unchanged", 0), "removed": kb.get("removed_local", 0),
                "bytes": kb.get("bytes_down", 0), "errors": kb.get("errors") or [],
                "generated": _dt.now().isoformat(timespec="seconds"), "hub": kb,
            })
        except Exception as e:
            return jsonify({"status": "error", "message": str(e)}), 502
    share = _update_share()
    if not share:
        return jsonify({"status": "error", "message": "Brak UPDATE_SHARE"}), 400
    if share.lower().startswith(("http://", "https://")):
        return jsonify({"status": "error",
                        "message": "Synchronizacja Bazy wiedzy działa tylko przez udział SMB"}), 400

    share_root = os.path.dirname(share.rstrip("/\\"))
    manifest_path = os.path.join(share_root, "kb_manifest.json")
    if not os.path.exists(manifest_path):
        return jsonify({"status": "error",
                        "message": "Brak kb_manifest.json na udziale"}), 400
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
    except Exception as e:
        return jsonify({"status": "error", "message": f"Manifest uszkodzony: {e}"}), 500

    kb_src_root = os.path.join(share_root, "kb")
    kb_dir = zuken_service.BAZA_WIEDZY_DIR
    state_path = os.path.join(DATA_DIR, ".kb_sync_state.json")
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        state = {}

    copied, skipped, removed_n, nbytes = 0, 0, 0, 0
    errors = []
    new_state = {}

    for rel, meta in (manifest.get("files") or {}).items():
        digest = meta.get("sha256")
        if not digest:
            continue
        local = os.path.join(kb_dir, rel.replace("/", os.sep))
        if state.get(rel) == digest and os.path.exists(local):
            new_state[rel] = digest
            skipped += 1
            continue
        # Plik lokalny istnieje i ma ten sam rozmiar — sprawdź hash zamiast kopiować
        if os.path.exists(local) and os.path.getsize(local) == meta.get("size"):
            try:
                if _sha256_file(local) == digest:
                    new_state[rel] = digest
                    skipped += 1
                    continue
            except Exception:
                pass
        src = os.path.join(kb_src_root, rel.replace("/", os.sep))
        try:
            os.makedirs(os.path.dirname(local), exist_ok=True)
            shutil.copy2(src, local)
            if _sha256_file(local) != digest:
                raise IOError("niezgodna suma kontrolna po kopiowaniu")
            new_state[rel] = digest
            copied += 1
            nbytes += meta.get("size") or 0
        except Exception as e:
            errors.append(f"{rel}: {e}")

    trash_dir = os.path.join(DATA_DIR, ".kb_removed")
    for rel in (manifest.get("removed") or []):
        local = os.path.join(kb_dir, rel.replace("/", os.sep))
        if os.path.exists(local):
            try:
                dst = os.path.join(trash_dir, rel.replace("/", os.sep))
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.move(local, dst)
                removed_n += 1
            except Exception as e:
                errors.append(f"{rel}: {e}")
        state.pop(rel, None)

    try:
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump(new_state, f)
    except Exception:
        pass

    return jsonify({
        "status": "ok" if not errors else "partial",
        "copied": copied, "skipped": skipped, "removed": removed_n,
        "bytes": nbytes,
        "errors": errors[:20],
        "generated": manifest.get("generated", ""),
    })

@app.route("/api/translate", methods=["POST"])
def api_translate():
    data = request.get_json() or {}
    text = data.get("text", "")
    translated = translate_pl_to_en(text)
    return jsonify({"translated": translated})

@app.route("/api/user-settings", methods=["GET", "POST"])
def api_user_settings():
    desktop_cfg_path = os.path.join(DATA_DIR, "desktop_config.json")
    if request.method == "POST":
        data = request.get_json() or {}
        cfg = {}
        if os.path.exists(desktop_cfg_path):
            try:
                with open(desktop_cfg_path, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
            except Exception:
                cfg = {}
        if "language" in data:
            cfg["language"] = data["language"]
        try:
            with open(desktop_cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2, ensure_ascii=False)
        except Exception as e:
            logging.warning(f"Nie udało się zapisać desktop_config.json: {e}")
        return jsonify({"ok": True, "settings": cfg})
    else:
        cfg = {}
        if os.path.exists(desktop_cfg_path):
            try:
                with open(desktop_cfg_path, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
            except Exception:
                cfg = {}
        return jsonify(cfg)

@app.route("/api/auth/login", methods=["POST"])
def auth_login():
    data = request.get_json() or {}
    username = (data.get("username") or "").strip().lower()
    password = data.get("password") or ""

    if not username or not password:
        return jsonify({"error": smsg("loginRequired")}), 400

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, username, password_hash, salt, full_name, email, phone, role, is_active, must_change_password, is_dev, department, is_manager, teams_webhook, is_ticket_admin
        FROM users
        WHERE LOWER(username) = ? ORDER BY id
    """, (username,))
    user = cursor.fetchone()

    if not user:
        conn.close()
        return jsonify({"error": smsg("badLogin")}), 401

    if not user["is_active"]:
        conn.close()
        return jsonify({"error": smsg("accountBlocked")}), 403

    if not verify_password(password, user["password_hash"], user["salt"]):
        conn.close()
        return jsonify({"error": smsg("badLogin")}), 401

    _LOGIN_PW_CACHE[user["username"].lower()] = password

    # Wygeneruj token (ważny np. 30 dni)
    token = secrets.token_urlsafe(32)
    now = _dt.now()
    expires = now + _td(days=30)

    cursor.execute("""
        INSERT INTO auth_tokens (token, user_id, created_at, expires_at)
        VALUES (?, ?, ?, ?)
    """, (token, user["id"], now.isoformat(timespec="seconds"), expires.isoformat(timespec="seconds")))
    conn.commit()
    conn.close()

    return jsonify({
        "token": token,
        "user": {
            "id": user["id"],
            "username": user["username"],
            "full_name": user["full_name"],
            "email": user["email"] or "",
            "phone": user["phone"] or "",
            "role": user["role"],
            "is_dev": bool(user["is_dev"]),
            "department": user["department"] or "",
            "is_manager": bool(user["is_manager"]),
            "is_ticket_admin": bool(user["is_ticket_admin"]),
            "must_change_password": bool(user["must_change_password"])
        }
    })

@app.route("/api/auth/me", methods=["GET"])
def auth_me():
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    return jsonify({
        "user": {
            "id": user["id"],
            "username": user["username"],
            "full_name": user["full_name"],
            "email": user["email"] or "",
            "phone": user.get("phone") or "",
            "role": user["role"],
            "is_dev": bool(user.get("is_dev", 0)),
            "department": user.get("department") or "",
            "is_manager": bool(user.get("is_manager", 0)),
            "is_ticket_admin": bool(user.get("is_ticket_admin", 0)),
            "must_change_password": bool(user.get("must_change_password", 0))
        }
    })

@app.route("/api/auth/logout", methods=["POST"])
def auth_logout():
    auth_header = request.headers.get("Authorization", "")
    token = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
    if token:
        conn = get_db_connection()
        conn.execute("DELETE FROM auth_tokens WHERE token = ?", (token,))
        conn.commit()
        conn.close()
    return jsonify({"status": "ok"})

@app.route("/api/auth/change-password", methods=["POST"])
def auth_change_password():
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("mustLogin")}), 401

    data = request.get_json() or {}
    old_pw = data.get("old_password", "")
    new_pw = data.get("new_password", "")

    if not new_pw or len(new_pw) < 4:
        return jsonify({"error": smsg("pwTooShort")}), 400

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT password_hash, salt, must_change_password FROM users WHERE id = ?", (user["id"],))
    row = cursor.fetchone()
    if not row:
        conn.close()
        return jsonify({"error": smsg("userNotFound")}), 404

    # Jeśli użytkownik nie jest w trybie wymuszonej zmiany, wymagaj podania poprawnego starego hasła
    if not row["must_change_password"]:
        if not old_pw or not verify_password(old_pw, row["password_hash"], row["salt"]):
            conn.close()
            return jsonify({"error": smsg("currentPwWrong")}), 400

    new_hash, new_salt = hash_password(new_pw)
    cursor.execute("UPDATE users SET password_hash = ?, salt = ?, must_change_password = 0 WHERE id = ?",
                   (new_hash, new_salt, user["id"]))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "message": smsg("pwChanged")})

@app.route("/api/auth/request-reset", methods=["POST"])
def auth_request_reset():
    """Generuje 6-cyfrowy kod i opcjonalnie wysyła e-mail."""
    data = request.get_json() or {}
    identifier = (data.get("identifier") or "").strip().lower()
    if not identifier:
        return jsonify({"error": smsg("loginOrEmail")}), 400

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, username, full_name, email, is_active
        FROM users
        WHERE LOWER(username) = ? OR LOWER(email) = ? ORDER BY id
    """, (identifier, identifier))
    user = cursor.fetchone()

    if not user or not user["is_active"]:
        conn.close()
        # Ze względów bezpieczeństwa nie ujawniamy czy użytkownik istnieje
        return jsonify({
            "status": "ok",
            "message": smsg("resetInfoMsg")
        })

    # Wygeneruj 6-cyfrowy kod PIN
    code = f"{secrets.randbelow(900000) + 100000}"
    now = _dt.now()
    expires = now + _td(minutes=15)

    # Wyczyść stare kody dla tego usera
    cursor.execute("DELETE FROM password_reset_codes WHERE user_id = ?", (user["id"],))
    cursor.execute("""
        INSERT INTO password_reset_codes (code, user_id, created_at, expires_at)
        VALUES (?, ?, ?, ?)
    """, (code, user["id"], now.isoformat(timespec="seconds"), expires.isoformat(timespec="seconds")))
    conn.commit()
    conn.close()

    sent, msg = send_reset_email(user["email"], user["full_name"], code)
    return jsonify({
        "status": "ok",
        "email_sent": sent,
        "has_email": bool(user["email"]),
        "message": msg if sent else smsg("codeGeneratedNoMail")
    })

@app.route("/api/auth/reset-password", methods=["POST"])
def auth_reset_password():
    data = request.get_json() or {}
    code = (data.get("code") or "").strip()
    new_pw = data.get("new_password", "")

    if not code or not new_pw:
        return jsonify({"error": smsg("codeAndPwRequired")}), 400
    if len(new_pw) < 4:
        return jsonify({"error": smsg("pwTooShort")}), 400

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT code, user_id, expires_at FROM password_reset_codes WHERE code = ?
    """, (code,))
    row = cursor.fetchone()

    if not row:
        conn.close()
        return jsonify({"error": smsg("badCode")}), 400

    expires_at = _dt.fromisoformat(row["expires_at"])
    if _dt.now() > expires_at:
        cursor.execute("DELETE FROM password_reset_codes WHERE code = ?", (code,))
        conn.commit()
        conn.close()
        return jsonify({"error": smsg("codeExpired")}), 400

    user_id = row["user_id"]
    new_hash, new_salt = hash_password(new_pw)
    cursor.execute("UPDATE users SET password_hash = ?, salt = ?, must_change_password = 0 WHERE id = ?",
                   (new_hash, new_salt, user_id))
    cursor.execute("DELETE FROM password_reset_codes WHERE user_id = ?", (user_id,))
    # Unieważnij wszystkie aktywne sesje tego użytkownika
    cursor.execute("DELETE FROM auth_tokens WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()

    return jsonify({"status": "ok", "message": smsg("pwReset")})

# ═══════════════════════════════════════════════════════════════════
# ZARZĄDZANIE UŻYTKOWNIKAMI
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/users/list", methods=["GET"])
def get_public_users_list():
    """Zwraca listę aktywnych użytkowników do wyboru w formularzach i przy oznaczaniu naprawy."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, username, full_name, role
        FROM users
        WHERE is_active = 1
        ORDER BY full_name ASC, username ASC
    """)
    rows = cursor.fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

@app.route("/api/users", methods=["GET"])

def get_users():
    user = get_current_user()
    if not user or user.get("role") != "admin":
        return jsonify({"error": smsg("adminRequired")}), 403

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, username, full_name, email, phone, role, is_active, must_change_password, is_dev, department, is_manager, teams_webhook, is_ticket_admin, created_at
        FROM users
        ORDER BY role ASC, username ASC
    """)
    rows = cursor.fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

@app.route("/api/users", methods=["POST"])
def create_user():
    current_user = get_current_user()
    if not current_user or current_user.get("role") != "admin":
        return jsonify({"error": smsg("adminRequired")}), 403

    data = request.get_json() or {}
    username = (data.get("username") or "").strip()
    full_name = (data.get("full_name") or "").strip()
    email = (data.get("email") or "").strip()
    phone = (data.get("phone") or "").strip()
    role = data.get("role", "technik")
    password = data.get("password", "")
    must_change = 1 if data.get("must_change_password", True) else 0

    if not username or not full_name:
        return jsonify({"error": smsg("userFieldsRequired")}), 400
    if not password or len(password) < 4:
        return jsonify({"error": smsg("pwTooShort")}), 400
    if role not in ("admin", "technik", "podglad", "operator"):
        return jsonify({"error": smsg("badRole")}), 400

    # is_dev może nadać tylko istniejący deweloper (albo DEV_USERS w config)
    is_dev = 1 if (data.get("is_dev") and current_user.get("is_dev")) else 0

    new_id = str(_uuid.uuid4())
    pw_hash, salt = hash_password(password)

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO users (id, username, password_hash, salt, full_name, email, phone, role, is_active, must_change_password, is_dev, department, is_manager, teams_webhook, is_ticket_admin, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            new_id,
            username,
            pw_hash,
            salt,
            full_name,
            email,
            phone,
            role,
            1,
            must_change,
            is_dev,
            (data.get("department") or "").strip(),
            1 if data.get("is_manager") else 0,
            (data.get("teams_webhook") or "").strip(),
            1 if data.get("is_ticket_admin") else 0,
            _dt.now().isoformat(timespec="seconds")
        ))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({"error": smsg("userExists", v=username)}), 409
    finally:
        conn.close()

    return jsonify({"status": "ok", "id": new_id}), 201

@app.route("/api/users/<user_id>", methods=["PUT"])
def update_user(user_id):
    current_user = get_current_user()
    if not current_user or current_user.get("role") != "admin":
        return jsonify({"error": smsg("adminRequired")}), 403

    data = request.get_json() or {}
    username = (data.get("username") or "").strip()
    full_name = (data.get("full_name") or "").strip()
    email = (data.get("email") or "").strip()
    phone = (data.get("phone") or "").strip()
    role = data.get("role", "technik")
    is_active = 1 if data.get("is_active", True) else 0
    must_change = 1 if data.get("must_change_password") else 0

    if not full_name:
        return jsonify({"error": smsg("fullNameRequired")}), 400
    if not username:
        return jsonify({"error": smsg("loginFieldRequired")}), 400
    if role not in ("admin", "technik", "podglad", "operator"):
        return jsonify({"error": smsg("badRole2")}), 400

    conn = get_db_connection()
    cursor = conn.cursor()
    # Zabezpieczenie przed odebraniem sobie uprawnień admina lub zablokowaniem jedynego admina
    if current_user["id"] == user_id and (role != "admin" or is_active == 0):
        conn.close()
        return jsonify({"error": smsg("cantSelfDemote")}), 400

    # is_dev zmienia tylko deweloper; deweloper nie może zdjąć flagi sam z siebie
    is_dev_field = ""
    dev_params = ()
    if "is_dev" in data:
        if not current_user.get("is_dev"):
            conn.close()
            return jsonify({"error": smsg("devRequired")}), 403
        if current_user["id"] == user_id and not data.get("is_dev"):
            conn.close()
            return jsonify({"error": smsg("cantSelfDemote")}), 400
        is_dev_field = ", is_dev = ?"
        dev_params = (1 if data.get("is_dev") else 0,)

    # Sprawdzenie czy nowy login nie jest już zajęty przez inne konto
    cursor.execute("SELECT id FROM users WHERE username = ? AND id != ?", (username, user_id))
    if cursor.fetchone():
        conn.close()
        return jsonify({"error": smsg("loginTaken", v=username)}), 409

    # Pola zgłoszeniowe — admin rejestru edytuje przy koncie (bootstrap flagi
    # is_ticket_admin; operatywnie zarządza nimi admin zgłoszeń w swoim panelu)
    ticket_fields = ""
    tf_params = ()
    if "department" in data:
        ticket_fields += ", department = ?"
        tf_params += ((data.get("department") or "").strip(),)
    if "is_manager" in data:
        ticket_fields += ", is_manager = ?"
        tf_params += (1 if data.get("is_manager") else 0,)
    if "teams_webhook" in data:
        ticket_fields += ", teams_webhook = ?"
        tf_params += ((data.get("teams_webhook") or "").strip(),)
    if "is_ticket_admin" in data:
        ticket_fields += ", is_ticket_admin = ?"
        tf_params += (1 if data.get("is_ticket_admin") else 0,)

    cursor.execute(f"""
        UPDATE users
        SET username = ?, full_name = ?, email = ?, phone = ?, role = ?, is_active = ?, must_change_password = ?{is_dev_field}{ticket_fields}
        WHERE id = ?
    """, (username, full_name, email, phone, role, is_active, must_change, *dev_params, *tf_params, user_id))
    conn.commit()
    conn.close()

    # Jeśli zmieniono dane bieżącego zalogowanego admina, zaktualizuj też kontekst sesji
    if current_user["id"] == user_id:
        current_user["username"] = username
        current_user["full_name"] = full_name
        current_user["email"] = email
        current_user["phone"] = phone
        current_user["role"] = role

    return jsonify({"status": "ok"})

@app.route("/api/users/<user_id>/reset-password", methods=["POST"])
def admin_reset_user_password(user_id):
    """Bezpośredni reset hasła użytkownika przez administratora."""
    current_user = get_current_user()
    if not current_user or current_user.get("role") != "admin":
        return jsonify({"error": smsg("adminRequired")}), 403

    data = request.get_json() or {}
    new_password = data.get("new_password", "")
    must_change = 1 if data.get("must_change_password", True) else 0

    if not new_password or len(new_password) < 4:
        return jsonify({"error": smsg("pwTooShort")}), 400

    pw_hash, salt = hash_password(new_password)
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE users SET password_hash = ?, salt = ?, must_change_password = ? WHERE id = ?
    """, (pw_hash, salt, must_change, user_id))
    cursor.execute("DELETE FROM auth_tokens WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "message": smsg("pwChanged")})

@app.route("/api/users/<user_id>", methods=["DELETE"])
def delete_user(user_id):
    current_user = get_current_user()
    if not current_user or current_user.get("role") != "admin":
        return jsonify({"error": smsg("adminRequired")}), 403

    if current_user["id"] == user_id:
        return jsonify({"error": smsg("cantSelfDelete")}), 400

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM users WHERE id = ?", (user_id,))
    cursor.execute("DELETE FROM auth_tokens WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok"})

# ═══════════════════════════════════════════════════════════════════
# SŁOWNIKI (LISTS)
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/lists", methods=["GET"])
def get_lists():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT value FROM lists WHERE key = 'lists'")
    row = cursor.fetchone()
    conn.close()
    if row:
        return jsonify(json.loads(row["value"]))
    return jsonify({})

@app.route("/api/lists", methods=["PUT"])
def save_lists():
    data = request.get_json() or {}
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT OR REPLACE INTO lists (key, value) VALUES ('lists', ?)",
        (json.dumps(data),)
    )
    conn.commit()
    checkpoint_wal(conn)
    conn.close()
    return jsonify({"status": "ok"})

@app.route("/api/records/rename-field", methods=["POST"])
def rename_records_field():
    """Masowa zmiana wartości słownikowej w rekordach (zmiana nazwy
    w Słownikach): field typ|klient|model, old -> new."""
    data = request.get_json() or {}
    field = (data.get("field") or "").strip()
    old = (data.get("old") or "").strip()
    new = (data.get("new") or "").strip()
    if field not in ("typ", "klient", "model") or not old or not new:
        return jsonify({"error": smsg("fieldRequired", v="field/old/new")}), 400
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(f"UPDATE records SET {field}=? WHERE {field}=?", (new, old))
    n = cur.rowcount
    conn.commit()
    checkpoint_wal(conn)
    conn.close()
    return jsonify({"status": "ok", "updated": n})


# ═══════════════════════════════════════════════════════════════════
# USTERKI (RECORDS)
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/records", methods=["GET"])
def get_records():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT r.*,
               (SELECT COUNT(*) FROM solutions s WHERE s.record_id = r.id) AS solutions_count
        FROM records r
        ORDER BY r.created DESC
    """)
    rows = cursor.fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

@app.route("/api/records", methods=["POST"])
def create_record():
    data = request.get_json() or {}
    required = ["klient", "model", "opisProblem", "typ"]
    for f in required:
        if not data.get(f):
            return jsonify({"error": smsg("fieldRequired", v=f)}), 400

    status = data.get("status", "open")
    fixed_at = data.get("fixed_at")
    if status == "fixed" and not fixed_at:
        fixed_at = _dt.now().isoformat(timespec="seconds")

    lang = _app_lang()
    opis_prob, opis_prob_en, opis_prob_de = _sync_lang_fields(data.get("opisProblem", ""), lang)
    opis_nap, opis_nap_en, opis_nap_de = _sync_lang_fields(data.get("opisNaprawa", ""), lang)

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO records (
            id, created, klient, model, projekt, vin, typ, element,
            opisProblem, opisNaprawa, status, created_by, fixed_by, fixed_at,
            opisProblem_en, opisNaprawa_en, opisProblem_de, opisNaprawa_de,
            updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        data.get("id"),
        data.get("created", _dt.now().isoformat(timespec="seconds")),
        data.get("klient", ""),
        data.get("model", ""),
        data.get("projekt", ""),
        data.get("vin", ""),
        data.get("typ", ""),
        data.get("element", ""),
        opis_prob,
        opis_nap,
        status,
        data.get("created_by", ""),
        data.get("fixed_by", ""),
        fixed_at,
        opis_prob_en,
        opis_nap_en,
        opis_prob_de,
        opis_nap_de,
        _dt.now().isoformat(timespec="seconds")
    ))
    conn.commit()
    checkpoint_wal(conn)
    conn.close()

    data["opisProblem"] = opis_prob
    data["opisNaprawa"] = opis_nap
    data["opisProblem_en"] = opis_prob_en
    data["opisNaprawa_en"] = opis_nap_en
    data["opisProblem_de"] = opis_prob_de
    data["opisNaprawa_de"] = opis_nap_de
    return jsonify(data), 201

@app.route("/api/records/<rec_id>", methods=["PUT"])
def update_record(rec_id):
    data = request.get_json() or {}
    status = data.get("status", "open")

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""SELECT fixed_by, fixed_at, created_by,
                             opisProblem, opisNaprawa,
                             opisProblem_en, opisNaprawa_en,
                             opisProblem_de, opisNaprawa_de
                      FROM records WHERE id=?""", (rec_id,))
    old_row = cursor.fetchone()
    old_fixed_by = (old_row["fixed_by"] if old_row else "") or ""
    old_fixed_at = old_row["fixed_at"] if old_row else None
    old_created_by = (old_row["created_by"] if old_row else "") or ""

    if "fixed_by" in data:
        fixed_by = data.get("fixed_by", "")
    else:
        fixed_by = old_fixed_by

    if "fixed_at" in data and data.get("fixed_at") is not None:
        fixed_at = data.get("fixed_at")
    else:
        fixed_at = old_fixed_at
    
    if status == "fixed" and not fixed_at:
        fixed_at = _dt.now().isoformat(timespec="seconds")
    elif status == "open":
        fixed_at = None
        fixed_by = ""

    created_by = data.get("created_by") if "created_by" in data else old_created_by

    lang = _app_lang()
    if "opisProblem" in data:
        opis_prob, opis_prob_en, opis_prob_de = _sync_lang_fields(
            data.get("opisProblem", ""), lang,
            old_row["opisProblem"] if old_row else "",
            old_row["opisProblem_en"] if old_row else "",
            old_row["opisProblem_de"] if old_row else "")
    else:
        opis_prob = old_row["opisProblem"] if old_row else ""
        opis_prob_en = old_row["opisProblem_en"] if old_row else ""
        opis_prob_de = old_row["opisProblem_de"] if old_row else ""
    if "opisNaprawa" in data:
        opis_nap, opis_nap_en, opis_nap_de = _sync_lang_fields(
            data.get("opisNaprawa", ""), lang,
            old_row["opisNaprawa"] if old_row else "",
            old_row["opisNaprawa_en"] if old_row else "",
            old_row["opisNaprawa_de"] if old_row else "")
    else:
        opis_nap = old_row["opisNaprawa"] if old_row else ""
        opis_nap_en = old_row["opisNaprawa_en"] if old_row else ""
        opis_nap_de = old_row["opisNaprawa_de"] if old_row else ""

    cursor.execute("""
        UPDATE records
        SET klient=?, model=?, projekt=?, vin=?, typ=?, element=?,
            opisProblem=?, opisNaprawa=?, status=?,
            created_by=COALESCE(NULLIF(?, ''), created_by),
            fixed_by=?, fixed_at=?,
            opisProblem_en=?, opisNaprawa_en=?, opisProblem_de=?, opisNaprawa_de=?,
            updated_at=?
        WHERE id=?
    """, (
        data.get("klient", ""),
        data.get("model", ""),
        data.get("projekt", ""),
        data.get("vin", ""),
        data.get("typ", ""),
        data.get("element", ""),
        opis_prob,
        opis_nap,
        status,
        created_by,
        fixed_by,
        fixed_at,
        opis_prob_en,
        opis_nap_en,
        opis_prob_de,
        opis_nap_de,
        _dt.now().isoformat(timespec="seconds"),
        rec_id
    ))
    conn.commit()
    checkpoint_wal(conn)
    conn.close()
    return jsonify({"status": "ok", "opisProblem": opis_prob, "opisNaprawa": opis_nap,
                    "opisProblem_en": opis_prob_en, "opisNaprawa_en": opis_nap_en,
                    "opisProblem_de": opis_prob_de, "opisNaprawa_de": opis_nap_de})

@app.route("/api/records/<rec_id>/status", methods=["PATCH"])
def update_status(rec_id):
    data = request.get_json() or {}
    status = data.get("status", "open")
    fixed_by = data.get("fixed_by", "")
    fixed_at = data.get("fixed_at")
    
    if status == "fixed" and not fixed_at:
        fixed_at = _dt.now().isoformat(timespec="seconds")
    elif status == "open":
        fixed_at = None
        fixed_by = ""

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE records
        SET status=?, fixed_by=?, fixed_at=?, updated_at=?
        WHERE id=?
    """, (status, fixed_by, fixed_at,
          _dt.now().isoformat(timespec="seconds"), rec_id))
    conn.commit()
    checkpoint_wal(conn)
    conn.close()
    return jsonify({"status": "ok"})

@app.route("/api/records/<rec_id>", methods=["DELETE"])
def delete_record(rec_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    # Tombstone'y dla scalania — najpierw zbierz ID wszystkich usuwanych wierszy
    sol_ids = [r["id"] for r in cursor.execute(
        "SELECT id FROM solutions WHERE record_id=?", (rec_id,)).fetchall()]
    for sid in sol_ids:
        _mark_deleted(cursor, "solutions", sid)
        for r2 in cursor.execute("SELECT id FROM solution_photos WHERE solution_id=?", (sid,)).fetchall():
            _mark_deleted(cursor, "solution_photos", r2["id"])
        for r2 in cursor.execute("SELECT id FROM solution_documents WHERE solution_id=?", (sid,)).fetchall():
            _mark_deleted(cursor, "solution_documents", r2["id"])
    for r2 in cursor.execute("SELECT id FROM photos WHERE record_id=?", (rec_id,)).fetchall():
        _mark_deleted(cursor, "photos", r2["id"])
    for r2 in cursor.execute("SELECT id FROM documents WHERE record_id=?", (rec_id,)).fetchall():
        _mark_deleted(cursor, "documents", r2["id"])
    _mark_deleted(cursor, "records", rec_id)
    # Usuń zdjęcia i dokumenty wariantów rozwiązań należących do tej usterki
    cursor.execute("""
        DELETE FROM solution_documents WHERE solution_id IN
        (SELECT id FROM solutions WHERE record_id=?)
    """, (rec_id,))
    cursor.execute("""
        DELETE FROM solution_photos WHERE solution_id IN
        (SELECT id FROM solutions WHERE record_id=?)
    """, (rec_id,))
    cursor.execute("DELETE FROM solutions WHERE record_id=?", (rec_id,))
    cursor.execute("DELETE FROM records WHERE id=?", (rec_id,))
    cursor.execute("DELETE FROM photos WHERE record_id=?", (rec_id,))
    cursor.execute("DELETE FROM documents WHERE record_id=?", (rec_id,))
    for r2 in cursor.execute("SELECT uid FROM defect_units WHERE record_id=?", (rec_id,)).fetchall():
        if r2["uid"]:
            _mark_deleted(cursor, "defect_units", r2["uid"])
    cursor.execute("DELETE FROM defect_units WHERE record_id=?", (rec_id,))
    conn.commit()
    checkpoint_wal(conn)
    conn.close()
    return jsonify({"status": "ok"})


# ── Listy usterek egzemplarzy pojazdów (unit defect lists) ──────────────

_UNIT_CODE_RE = re.compile(r"^[A-Za-z0-9\-_/# ]{2,40}$")
_UNIT_PS_RE = re.compile(r"^([A-Za-z]+\d+)")


def _unit_code_ok(code):
    code = (code or "").strip().upper()
    return code if _UNIT_CODE_RE.match(code) else ""


def _unit_ps_prefix(code):
    """Prefiks serii z kodu egzemplarza: 'PS011871-236' -> 'PS011871'."""
    m = _UNIT_PS_RE.match((code or "").strip().upper())
    return m.group(1) if m else ""


def _unit_suffix(code):
    """Numer egzemplarza z kodu: 'PS011871-236' -> '236'."""
    return (code or "").strip().upper().rsplit("-", 1)[-1]


def _unit_in_range(code, row):
    """Czy egzemplarz `code` pasuje do wpisu seryjnego `row` (scope='range')."""
    if _unit_ps_prefix(code) != (row["unit_code"] or "").upper():
        return False
    suf = _unit_suffix(code)
    r_from = (row["range_from"] or "").strip()
    r_to = (row["range_to"] or "").strip()
    try:
        n, a, b = int(suf), int(r_from or 0), int(r_to or 999999)
        return a <= n <= b
    except ValueError:
        lo, hi = min(r_from, r_to), max(r_from, r_to)
        return lo <= suf <= hi


def _unit_rep_get(rep, code):
    """repaired_units[code] -> (data, technik); format stary 'data' lub
    nowy {'date': ..., 'by': ...}."""
    v = rep.get(code)
    if isinstance(v, dict):
        return (v.get("date") or ""), (v.get("by") or "")
    return (v or ""), ""


def _unit_solutions_map(conn, rec_ids):
    """Warianty rozwiązań -> {record_id: [{id, numer, tytul, opis}]}."""
    out = {}
    for rid in rec_ids:
        rows = conn.execute(
            "SELECT id, numer, tytul, opis FROM solutions WHERE record_id=? ORDER BY numer",
            (rid,)).fetchall()
        out[rid] = [dict(x) for x in rows]
    return out


def _unit_items(conn, code):
    """Pozycje listy egzemplarza: wpisy unit + pasujące wpisy seryjne."""
    rows = conn.execute("""
        SELECT du.id AS entry_id, du.unit_code, du.scope, du.solution_id,
               du.range_from, du.range_to, du.repaired_units,
               du.note AS unit_note, du.repaired_at, du.repaired_by,
               du.created AS linked_at, du.created_by AS linked_by,
               r.id AS record_id, r.opisProblem, r.opisNaprawa, r.element,
               r.typ, r.projekt, r.klient, r.model, r.status, r.created,
               (SELECT COUNT(*) FROM solutions s WHERE s.record_id = r.id)
                   AS solutions_count
        FROM defect_units du
        JOIN records r ON r.id = du.record_id
        WHERE (du.scope = 'unit' AND du.unit_code = ?)
           OR (du.scope = 'range' AND du.unit_code = ?)
        ORDER BY du.id
    """, (code, _unit_ps_prefix(code))).fetchall()

    items, rec_ids = [], []
    for r in rows:
        d = dict(r)
        if d["scope"] == "range":
            if not _unit_in_range(code, d):
                continue
            try:
                rep = json.loads(d.get("repaired_units") or "{}")
            except Exception:
                rep = {}
            d["repaired_at"], d["repaired_by"] = _unit_rep_get(rep, code)
        items.append(d)
        rec_ids.append(d["record_id"])

    sols = _unit_solutions_map(conn, set(rec_ids))
    for d in items:
        d["solutions"] = sols.get(d["record_id"], [])
        d["solution_label"] = next(
            (f"{x['numer']}: {x['tytul']}" for x in d["solutions"]
             if x["id"] == d.get("solution_id")), "")

    # Zgłoszenia powiązane z usterką (poza trybem serwera tabela tickets jest pusta)
    try:
        uniq = sorted(set(rec_ids))
        if uniq:
            ph = ",".join("?" for _ in uniq)
            tmap = {}
            for tr in conn.execute(
                    f"SELECT id, number, type, status, record_id FROM tickets WHERE record_id IN ({ph})",
                    tuple(uniq)).fetchall():
                tmap.setdefault(tr["record_id"], []).append(
                    {"id": tr["id"], "number": tr["number"],
                     "type": tr["type"], "status": tr["status"]})
            for d in items:
                d["tickets"] = tmap.get(d["record_id"], [])
    except Exception:
        pass
    return items


def _unit_absorb_in_range(cur, rec_id, ps_prefix, r_from, r_to, sol_id,
                          rep_units, note_val):
    """Wchłania pojedyncze wpisy (scope='unit') tej usterki, których egzemplarz
    mieści się w nowym zakresie serii: przenosi datę naprawy do rep_units,
    scala notatki i kasuje wpis. Wpis z INNYM niepustym wariantem zostaje —
    to informacja, że ten egzemplarz naprawiono inaczej."""
    rng = {"unit_code": ps_prefix, "range_from": r_from, "range_to": r_to}
    cands = cur.execute(
        "SELECT id, uid, unit_code, solution_id, repaired_at, repaired_by, note "
        "FROM defect_units WHERE record_id=? AND scope='unit' "
        "AND COALESCE(solution_id,'') IN ('', ?)",
        (rec_id, sol_id)).fetchall()
    notes = [note_val] if note_val else []
    absorbed = 0
    for ce in cands:
        if not _unit_in_range(ce["unit_code"], rng):
            continue
        if (ce["repaired_at"] or "").strip() or (ce["repaired_by"] or "").strip():
            rep_units[ce["unit_code"]] = {
                "date": (ce["repaired_at"] or "").strip(),
                "by": (ce["repaired_by"] or "").strip()}
        if (ce["note"] or "").strip():
            notes.append(f"{ce['unit_code']}: {ce['note']}")
        if ce["uid"]:
            _mark_deleted(cur, "defect_units", ce["uid"])
        cur.execute("DELETE FROM defect_units WHERE id=?", (ce["id"],))
        absorbed += 1
    if absorbed and len(notes) > 1:
        return "; ".join(notes)
    return notes[0] if notes else ""


@app.route("/api/unit-lists", methods=["GET"])
def api_unit_lists():
    """Znane egzemplarze (unit_code) — opcjonalnie filtr ?ps=PS011871."""
    prefix = (request.args.get("ps") or "").strip().upper()
    conn = get_db_connection()
    rows = conn.execute(
        "SELECT unit_code, COUNT(*) AS n, "
        "SUM(CASE WHEN COALESCE(repaired_at,'')='' THEN 1 ELSE 0 END) AS open_n "
        "FROM defect_units WHERE scope='unit' "
        "GROUP BY unit_code").fetchall()
    series = conn.execute(
        "SELECT unit_code, range_from, range_to, repaired_units "
        "FROM defect_units WHERE scope='range'").fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        if prefix and not d["unit_code"].upper().startswith(prefix):
            continue
        d["open_n"] = d["open_n"] or 0
        for sr in series:
            if _unit_in_range(d["unit_code"], sr):
                d["n"] += 1
                try:
                    rep = json.loads(sr["repaired_units"] or "{}")
                except Exception:
                    rep = {}
                rep_date, _rep_by = _unit_rep_get(rep, d["unit_code"])
                if not rep_date.strip():
                    d["open_n"] += 1
        out.append(d)
    out.sort(key=lambda d: (_unit_suffix(d["unit_code"]), d["unit_code"]))
    return jsonify(out)


@app.route("/api/unit-lists/<unit_code>", methods=["GET"])
def api_unit_list_get(unit_code):
    code = _unit_code_ok(unit_code)
    if not code:
        return jsonify({"error": smsg("fieldRequired", v="unit_code")}), 400
    conn = get_db_connection()
    items = _unit_items(conn, code)
    conn.close()
    return jsonify({"unit_code": code, "items": items})


@app.route("/api/unit-lists/<unit_code>/entries", methods=["POST"])
def api_unit_list_add(unit_code):
    """Szybkie dodanie: nowa usterka + przypięcie do egzemplarza."""
    code = _unit_code_ok(unit_code)
    data = request.get_json() or {}
    if not code or not (data.get("opisProblem") or "").strip():
        return jsonify({"error": smsg("fieldRequired", v="opisProblem")}), 400

    lang = _app_lang()
    opis_prob, opis_prob_en, opis_prob_de = _sync_lang_fields(
        data.get("opisProblem", ""), lang)
    rec_id = str(_uuid.uuid4())
    now = _dt.now().isoformat(timespec="seconds")

    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO records (id, created, klient, model, projekt, vin, typ,
            element, opisProblem, opisNaprawa, status, created_by,
            opisProblem_en, opisNaprawa_en, opisProblem_de, opisNaprawa_de, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?)
    """, (rec_id, now, data.get("klient", ""), data.get("model", ""),
          data.get("projekt", ""), data.get("vin", ""),
          data.get("typ", ""), data.get("element", ""),
          opis_prob, "", data.get("created_by", ""),
          opis_prob_en, "", opis_prob_de, "", now))
    cur.execute("""
        INSERT INTO defect_units (record_id, unit_code, note, created, created_by, uid, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (rec_id, code, (data.get("note") or "").strip(), now,
          data.get("created_by", ""), str(_uuid.uuid4()), now))
    conn.commit()
    checkpoint_wal(conn)
    conn.close()
    return jsonify({"status": "ok", "record_id": rec_id}), 201


@app.route("/api/unit-lists/<unit_code>/link", methods=["POST"])
def api_unit_list_link(unit_code):
    """Przypięcie istniejącej usterki do egzemplarza (opcjonalnie wariant)
    albo oznaczenie jej jako seryjnej (scope='range' + range_from/to)."""
    code = _unit_code_ok(unit_code)
    data = request.get_json() or {}
    rec_id = (data.get("record_id") or "").strip()
    scope = "range" if data.get("scope") == "range" else "unit"
    sol_id = (data.get("solution_id") or "").strip()
    if not code or not rec_id:
        return jsonify({"error": smsg("fieldRequired", v="record_id")}), 400

    target = (_unit_ps_prefix(code) or code) if scope == "range" else code
    r_from = (data.get("range_from") or "").strip()
    r_to = (data.get("range_to") or "").strip()
    if scope == "range" and not (r_from or r_to):
        return jsonify({"error": smsg("fieldRequired", v="range")}), 400

    conn = get_db_connection()
    cur = conn.cursor()
    if not cur.execute("SELECT 1 FROM records WHERE id=?", (rec_id,)).fetchone():
        conn.close()
        return jsonify({"error": "record not found"}), 404
    if sol_id and not cur.execute(
            "SELECT 1 FROM solutions WHERE id=? AND record_id=?",
            (sol_id, rec_id)).fetchone():
        conn.close()
        return jsonify({"error": "solution not found"}), 404
    # carry_from: konwersja wpisu unit->range — przenieś wariant, notatkę
    # i datę naprawy źródłowego wpisu, zanim zostanie usunięty przez klienta.
    carry = None
    carry_id = data.get("carry_from")
    if carry_id:
        carry = cur.execute(
            "SELECT * FROM defect_units WHERE id=?", (carry_id,)).fetchone()
    if carry:
        if not sol_id:
            sol_id = (carry["solution_id"] or "")
    note_val = (data.get("note") or "").strip() or \
        ((carry["note"] or "") if carry else "")
    rep_units = {}
    if carry and scope == "range":
        if (carry["unit_code"] or "").strip() and (
                (carry["repaired_at"] or "").strip()
                or (carry["repaired_by"] or "").strip()):
            rep_units[carry["unit_code"]] = {
                "date": (carry["repaired_at"] or "").strip(),
                "by": (carry["repaired_by"] or "").strip()}
        try:
            rep_units.update(json.loads(carry["repaired_units"] or "{}"))
        except Exception:
            pass

    dup = cur.execute("""
        SELECT 1 FROM defect_units
        WHERE record_id=? AND unit_code=? AND COALESCE(solution_id,'')=?
          AND scope=? AND COALESCE(range_from,'')=? AND COALESCE(range_to,'')=?
    """, (rec_id, target, sol_id, scope, r_from, r_to)).fetchone()
    if dup:
        conn.close()
        return jsonify({"error": "already linked", "status": "duplicate"}), 409
    cur.execute("""
        INSERT INTO defect_units (record_id, unit_code, solution_id, scope,
            range_from, range_to, repaired_units, note, created, created_by, uid, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (rec_id, target, sol_id, scope, r_from, r_to,
          json.dumps(rep_units, ensure_ascii=False) if rep_units else "",
          note_val,
          _dt.now().isoformat(timespec="seconds"),
          data.get("created_by", ""), str(_uuid.uuid4()),
          _dt.now().isoformat(timespec="seconds")))
    if scope == "range":
        new_id = cur.lastrowid
        note_val = _unit_absorb_in_range(
            cur, rec_id, target, r_from, r_to, sol_id, rep_units, note_val)
        cur.execute(
            "UPDATE defect_units SET repaired_units=?, note=?, updated_at=? WHERE id=?",
            (json.dumps(rep_units, ensure_ascii=False) if rep_units else "",
             note_val, _dt.now().isoformat(timespec="seconds"), new_id))
    conn.commit()
    checkpoint_wal(conn)
    conn.close()
    return jsonify({"status": "ok"}), 201


@app.route("/api/unit-entries/<int:entry_id>", methods=["PATCH"])
def api_unit_entry_patch(entry_id):
    """Aktualizacja uwag / daty naprawy / wariantu pozycji listy.
    Dla wpisów seryjnych: unit_repair={code,date} per egzemplarz."""
    data = request.get_json() or {}
    conn = get_db_connection()
    cur = conn.cursor()
    row = cur.execute(
        "SELECT scope, repaired_units FROM defect_units WHERE id=?",
        (entry_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"error": "not found"}), 404
    sets, vals = [], []
    if "note" in data:
        sets.append("note = ?")
        vals.append((data.get("note") or "").strip())
    if "solution_id" in data:
        sol_id = (data.get("solution_id") or "").strip()
        if sol_id and not cur.execute(
                "SELECT 1 FROM solutions WHERE id=?", (sol_id,)).fetchone():
            conn.close()
            return jsonify({"error": "solution not found"}), 404
        sets.append("solution_id = ?")
        vals.append(sol_id)
    if "repaired_at" in data:
        sets.append("repaired_at = ?")
        vals.append((data.get("repaired_at") or "").strip())
    if "repaired_by" in data:
        sets.append("repaired_by = ?")
        vals.append((data.get("repaired_by") or "").strip())
    if row["scope"] == "range" and ("range_from" in data or "range_to" in data):
        r_from = (data.get("range_from") or "").strip()
        r_to = (data.get("range_to") or "").strip()
        if not (r_from or r_to):
            conn.close()
            return jsonify({"error": "empty range"}), 400
        sets.append("range_from = ?")
        vals.append(r_from)
        sets.append("range_to = ?")
        vals.append(r_to)
        try:
            rep = json.loads(row["repaired_units"] or "{}")
        except Exception:
            rep = {}
        if rep:
            lo = int(r_from) if r_from.isdigit() else None
            hi = int(r_to) if r_to.isdigit() else None
            kept = {}
            for uc, dt in rep.items():
                suf = uc.rsplit("-", 1)[-1]
                n = int(suf) if suf.isdigit() else None
                if n is not None and (lo is None or n >= lo) and (hi is None or n <= hi):
                    kept[uc] = dt
            if kept != rep:
                sets.append("repaired_units = ?")
                vals.append(json.dumps(kept, ensure_ascii=False))
    ur = data.get("unit_repair")
    if isinstance(ur, dict) and row["scope"] == "range":
        ucode = _unit_code_ok(ur.get("code"))
        if ucode:
            try:
                rep = json.loads(row["repaired_units"] or "{}")
            except Exception:
                rep = {}
            date = (ur.get("date") or "").strip()
            by = (ur.get("by") or "").strip()
            if date or by:
                prev = rep.get(ucode)
                if not isinstance(prev, dict):
                    prev = {"date": prev or "", "by": ""}
                rep[ucode] = {"date": date or prev.get("date", ""),
                              "by": by or prev.get("by", "")}
            else:
                rep.pop(ucode, None)
            sets.append("repaired_units = ?")
            vals.append(json.dumps(rep, ensure_ascii=False))
    if not sets:
        conn.close()
        return jsonify({"error": "nothing to update"}), 400
    sets.append("updated_at = ?")
    vals.append(_dt.now().isoformat(timespec="seconds"))
    vals.append(entry_id)
    cur.execute(f"UPDATE defect_units SET {', '.join(sets)} WHERE id = ?", vals)
    if row["scope"] == "range" and ("range_from" in data or "range_to" in data):
        full = cur.execute(
            "SELECT record_id, unit_code, solution_id, range_from, range_to, "
            "repaired_units, note FROM defect_units WHERE id=?",
            (entry_id,)).fetchone()
        try:
            rep2 = json.loads(full["repaired_units"] or "{}")
        except Exception:
            rep2 = {}
        note2 = _unit_absorb_in_range(
            cur, full["record_id"], full["unit_code"], full["range_from"],
            full["range_to"], full["solution_id"] or "", rep2,
            full["note"] or "")
        cur.execute(
            "UPDATE defect_units SET repaired_units=?, note=?, updated_at=? WHERE id=?",
            (json.dumps(rep2, ensure_ascii=False) if rep2 else "",
             note2, _dt.now().isoformat(timespec="seconds"), entry_id))
    conn.commit()
    checkpoint_wal(conn)
    conn.close()
    return jsonify({"status": "ok"})


@app.route("/api/unit-entries/<int:entry_id>", methods=["DELETE"])
def api_unit_entry_delete(entry_id):
    """Odpięcie usterki od egzemplarza (samej usterki nie usuwa)."""
    conn = get_db_connection()
    _r = conn.execute("SELECT uid FROM defect_units WHERE id = ?", (entry_id,)).fetchone()
    if _r and _r["uid"]:
        _mark_deleted(conn.cursor(), "defect_units", _r["uid"])
    conn.execute("DELETE FROM defect_units WHERE id = ?", (entry_id,))
    conn.commit()
    checkpoint_wal(conn)
    conn.close()
    return jsonify({"status": "ok"})


@app.route("/api/unit-lists/<unit_code>/export", methods=["GET"])
def api_unit_list_export(unit_code):
    """CSV listy usterek egzemplarza dla działu jakości (UTF-8 BOM, ';')."""
    code = _unit_code_ok(unit_code)
    if not code:
        return jsonify({"error": "bad unit_code"}), 400
    conn = get_db_connection()
    items = _unit_items(conn, code)
    conn.close()
    import csv, io as _io
    buf = _io.StringIO()
    w = csv.writer(buf, delimiter=";")
    lang = _app_lang()
    headers = {"pl": ["Lp", "Usterka", "Wariant", "Seria", "Status rozwiązania",
                      "Warianty", "Data naprawy", "Naprawił", "Uwagi"],
               "en": ["No.", "Defect", "Variant", "Series", "Solution status",
                      "Variants", "Repair date", "Repaired by", "Notes"],
               "de": ["Nr.", "Mangel", "Variante", "Serie", "Lösungsstatus",
                      "Varianten", "Reparaturdatum", "Repariert von", "Bemerkungen"]}
    w.writerow(headers.get(lang, headers["pl"]))
    for i, it in enumerate(items, 1):
        series = ""
        if it.get("scope") == "range":
            series = f"{it['range_from']}-{it['range_to']}"
        w.writerow([i, it["opisProblem"], it.get("solution_label", ""),
                    series, it["status"], it["solutions_count"],
                    it["repaired_at"], it.get("repaired_by", ""),
                    it["unit_note"]])
    data = buf.getvalue().encode("utf-8-sig")
    return Response(data, mimetype="text/csv", headers={
        "Content-Disposition": f'attachment; filename="Lista_usterek_{code}.csv"'})


def _unit_report_units(conn, ps):
    """Wszystkie egzemplarze projektu `ps`: wpisy pojedyncze + rozwinięte zakresy serii."""
    ps = (ps or "").strip().upper()
    found = set()
    for r in conn.execute("SELECT unit_code FROM defect_units WHERE scope='unit'").fetchall():
        c = (r["unit_code"] or "").strip().upper()
        if c and _unit_ps_prefix(c) == ps:
            found.add(c)
    for r in conn.execute(
            "SELECT unit_code, range_from, range_to FROM defect_units WHERE scope='range'").fetchall():
        if (r["unit_code"] or "").strip().upper() != ps:
            continue
        a, b = (r["range_from"] or "").strip(), (r["range_to"] or "").strip()
        try:
            lo, hi = int(a), int(b)
        except ValueError:
            continue
        if 0 <= hi - lo < 2000:
            found.update(f"{ps}-{n:0{max(len(a), 3)}d}" for n in range(lo, hi + 1))
    return sorted(found, key=lambda c: (_unit_suffix(c).zfill(8), c))


def _unit_compress(codes):
    """['PS1-041','PS1-042','PS1-044'] -> '041–042, 044' (po numerach egzemplarzy)."""
    nums = []
    for c in codes:
        x = _unit_suffix(c)
        if not x.isdigit():
            return ", ".join(_unit_suffix(k) for k in codes)
        nums.append((int(x), len(x)))
    out, i = [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1][0] == nums[j][0] + 1:
            j += 1
        w = nums[i][1]
        out.append(f"{nums[i][0]:0{w}d}" if i == j else f"{nums[i][0]:0{w}d}–{nums[j][0]:0{w}d}")
        i = j + 1
    return ", ".join(out)


def _unit_report_build(conn, ps, units):
    """Zestawienie usterek dla wskazanych egzemplarzy (usterka -> egzemplarze)."""
    defects = {}
    klient = model = ""
    for code in units:
        for it in _unit_items(conn, code):
            klient = klient or (it.get("klient") or "")
            model = model or (it.get("model") or "")
            d = defects.setdefault(it["record_id"], {
                "record_id": it["record_id"], "opis": it.get("opisProblem") or "",
                "typ": it.get("typ") or "", "element": it.get("element") or "",
                "units": {}, "solutions": []})
            lab = it.get("solution_label") or ""
            if lab and lab not in d["solutions"]:
                d["solutions"].append(lab)
            e = d["units"].setdefault(code, {"date": "", "by": "", "note": ""})
            if (it.get("repaired_at") or "").strip():
                e["date"], e["by"] = it["repaired_at"].strip(), (it.get("repaired_by") or "").strip()
            if it.get("unit_note"):
                e["note"] = "; ".join(x for x in (e["note"], it["unit_note"]) if x)
    rows = []
    for d in defects.values():
        us = sorted(d["units"], key=lambda c: (_unit_suffix(c).zfill(8), c))
        rep = [c for c in us if d["units"][c]["date"]]
        opn = [c for c in us if not d["units"][c]["date"]]
        by_note = {}
        for c in us:
            for part in d["units"][c]["note"].split("; "):
                if part.strip():
                    by_note.setdefault(part.strip(), []).append(c)
        notes = [(txt if len(cs) == len(us) else f"{_unit_compress(cs)}: {txt}")
                 for txt, cs in by_note.items()]
        rows.append({
            "record_id": d["record_id"], "opis": d["opis"], "typ": d["typ"],
            "element": d["element"], "solutions": d["solutions"],
            "count": len(us), "repaired_n": len(rep), "open_n": len(opn),
            "units": us, "units_label": _unit_compress(us),
            "open_label": _unit_compress(opn),
            "dates": sorted({d["units"][c]["date"] for c in rep}),
            "by": sorted({d["units"][c]["by"] for c in rep if d["units"][c]["by"]}),
            "notes": notes, "cells": d["units"]})
    rows.sort(key=lambda r: (-r["count"], r["opis"].lower()))
    total = sum(r["count"] for r in rows)
    done = sum(r["repaired_n"] for r in rows)
    return {"ps": ps, "klient": klient, "model": model, "units": units,
            "defects": rows,
            "totals": {"units": len(units), "defects": len(rows),
                       "items": total, "repaired": done, "open": total - done}}


def _unit_report_args():
    ps = (request.args.get("ps") or "").strip().upper()
    conn = get_db_connection()
    try:
        avail = _unit_report_units(conn, ps) if ps else []
        want = {_unit_code_ok(x) for x in (request.args.get("units") or "").split(",") if x.strip()}
        units = [c for c in avail if c in want] if want else avail
        return ps, avail, units, _unit_report_build(conn, ps, units)
    finally:
        conn.close()


@app.route("/api/unit-report", methods=["GET"])
def api_unit_report():
    """Zestawienie usterek serii/wybranych egzemplarzy: ?ps=PS012056[&units=PS012056-041,...]"""
    ps, avail, units, rep = _unit_report_args()
    if not ps:
        return jsonify({"error": smsg("fieldRequired", v="ps")}), 400
    rep["available_units"] = avail
    return jsonify(rep)


def _xlsx_col(n):
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _xlsx_build(sheets):
    """Minimalny zapis XLSX (stdlib). sheets=[{name, widths, rows:[[val|(val, styl)]], freeze:(wiersze, kolumny)}]
    styl: 0 zwykły, 1 nagłówek, 2 zielony, 3 pomarańczowy, 4 pogrubiony."""
    import zipfile
    from xml.sax.saxutils import escape
    bio = io.BytesIO()
    z = zipfile.ZipFile(bio, "w", zipfile.ZIP_DEFLATED)
    n_sh = len(sheets)
    z.writestr("[Content_Types].xml",
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        + "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' for i in range(1, n_sh + 1))
        + '</Types>')
    z.writestr("_rels/.rels",
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
    z.writestr("xl/workbook.xml",
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
        + "".join(f'<sheet name="{escape(sh["name"])}" sheetId="{i}" r:id="rId{i}"/>' for i, sh in enumerate(sheets, 1))
        + '</sheets></workbook>')
    z.writestr("xl/_rels/workbook.xml.rels",
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>' for i in range(1, n_sh + 1))
        + f'<Relationship Id="rId{n_sh + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>')
    border = '<border><left style="thin"><color rgb="FFBBBBBB"/></left><right style="thin"><color rgb="FFBBBBBB"/></right><top style="thin"><color rgb="FFBBBBBB"/></top><bottom style="thin"><color rgb="FFBBBBBB"/></bottom><diagonal/></border>'
    fills = ['<fill><patternFill patternType="none"/></fill>', '<fill><patternFill patternType="gray125"/></fill>']
    for rgb in ("FFD9D9D9", "FFC6EFCE", "FFFFE0B2"):
        fills.append(f'<fill><patternFill patternType="solid"><fgColor rgb="{rgb}"/><bgColor indexed="64"/></patternFill></fill>')
    xfs = [(0, 0, 1), (1, 2, 1), (0, 3, 1), (0, 4, 1), (1, 0, 0)]
    z.writestr("xl/styles.xml",
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="2"><font><sz val="10"/><name val="Arial"/></font><font><b/><sz val="10"/><name val="Arial"/></font></fonts>'
        f'<fills count="{len(fills)}">{"".join(fills)}</fills><borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border>{border}</borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        f'<cellXfs count="{len(xfs)}">'
        + "".join(f'<xf numFmtId="0" fontId="{f}" fillId="{fl}" borderId="{b}" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>' for f, fl, b in xfs)
        + '</cellXfs></styleSheet>')
    for i, sh in enumerate(sheets, 1):
        x = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">']
        fr, fc = sh.get("freeze", (0, 0))
        if fr or fc:
            pane = (f'xSplit="{fc}" ' if fc else "") + (f'ySplit="{fr}" ' if fr else "")
            ap = "bottomRight" if fr and fc else ("bottomLeft" if fr else "topRight")
            x.append(f'<sheetViews><sheetView workbookViewId="0"><pane {pane}topLeftCell="{_xlsx_col(fc + 1)}{fr + 1}" activePane="{ap}" state="frozen"/></sheetView></sheetViews>')
        x.append("<cols>" + "".join(f'<col min="{n}" max="{n}" width="{w}" customWidth="1"/>' for n, w in enumerate(sh["widths"], 1)) + "</cols><sheetData>")
        for ri, row in enumerate(sh["rows"], 1):
            x.append(f'<row r="{ri}">')
            for ci, cell in enumerate(row, 1):
                v, st = cell if isinstance(cell, tuple) else (cell, 0)
                ref = f"{_xlsx_col(ci)}{ri}"
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    x.append(f'<c r="{ref}" s="{st}"><v>{v}</v></c>')
                else:
                    x.append(f'<c r="{ref}" s="{st}" t="inlineStr"><is><t xml:space="preserve">{escape(str(v or ""))}</t></is></c>')
            x.append("</row>")
        x.append("</sheetData></worksheet>")
        z.writestr(f"xl/worksheets/sheet{i}.xml", "".join(x))
    z.close()
    return bio.getvalue()


@app.route("/api/unit-report/xlsx", methods=["GET"])
def api_unit_report_xlsx():
    """Excel zestawienia: arkusz 'Lista usterek' + arkusz 'Macierz' (usterka x egzemplarz)."""
    ps, avail, units, rep = _unit_report_args()
    if not ps:
        return jsonify({"error": smsg("fieldRequired", v="ps")}), 400
    tt = rep["totals"]
    head = ["Lp", "Usterka", "Typ", "Element", "Rozwiązanie", "Liczba szt.", "Naprawione",
            "Do zrobienia", "Egzemplarze", "Nienaprawione egz.", "Daty naprawy", "Naprawił", "Uwagi"]
    lst = [
        [("Zestawienie usterek", 4), f"{rep['klient']} {rep['model']}".strip(), ps],
        [("Egzemplarze", 4), _unit_compress(units) or "-", f"{tt['units']} szt."],
        [("Podsumowanie", 4), f"Usterek: {tt['defects']}",
         f"Pozycji: {tt['items']}, naprawionych: {tt['repaired']}, otwartych: {tt['open']}"],
        [("Wygenerowano", 4), _dt.now().strftime("%Y-%m-%d %H:%M")],
        [""],
        [(h, 1) for h in head]]
    for i, r in enumerate(rep["defects"], 1):
        st = 2 if r["open_n"] == 0 else 3
        lst.append([i, r["opis"], r["typ"], r["element"], "\n".join(r["solutions"]), r["count"],
                    (r["repaired_n"], st), (r["open_n"], st), r["units_label"], r["open_label"],
                    ", ".join(r["dates"]), ", ".join(r["by"]), "\n".join(r["notes"])])
    mat = [[("Usterka", 1), ("Element", 1)] + [(_unit_suffix(c), 1) for c in units] + [("Razem", 1)]]
    for r in rep["defects"]:
        row = [r["opis"], r["element"]]
        for c in units:
            e = r["cells"].get(c)
            row.append(("", 0) if not e else (("✔ " + e["date"], 2) if e["date"] else ("do zrobienia", 3)))
        row.append((f"{r['repaired_n']}/{r['count']}", 4))
        mat.append(row)
    sheets = [
        {"name": "Lista usterek", "rows": lst, "freeze": (6, 0),
         "widths": [5, 48, 18, 22, 34, 10, 11, 11, 22, 18, 18, 22, 34]},
        {"name": "Macierz", "rows": mat, "freeze": (1, 2),
         "widths": [48, 22] + [14] * len(units) + [9]}]
    return Response(_xlsx_build(sheets),
                    mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="Zestawienie_usterek_{ps}.xlsx"'})


@app.route("/api/import", methods=["POST"])
def import_data():
    mode = request.args.get("mode", "merge")
    data = request.get_json() or {}
    recs = data.get("records", [])
    lists = data.get("lists", {})

    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        if mode == "replace":
            cursor.execute("DELETE FROM solution_documents")
            cursor.execute("DELETE FROM solution_photos")
            cursor.execute("DELETE FROM solutions")
            cursor.execute("DELETE FROM records")
            cursor.execute("DELETE FROM photos")
            cursor.execute("DELETE FROM documents")
            cursor.execute("DELETE FROM lists")

        imported_count = 0
        for r in recs:
            cursor.execute("""
                INSERT OR IGNORE INTO records
                (id, created, klient, model, projekt, vin, typ, element,
                 opisProblem, opisNaprawa, status, created_by, fixed_by, fixed_at,
                 opisProblem_en, opisNaprawa_en, opisProblem_de, opisNaprawa_de,
                 updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                r.get("id"),
                r.get("created", _dt.now().isoformat(timespec="seconds")),
                r.get("klient", ""),
                r.get("model", ""),
                r.get("projekt", ""),
                r.get("vin", ""),
                r.get("typ", ""),
                r.get("element", ""),
                r.get("opisProblem", ""),
                r.get("opisNaprawa", ""),
                r.get("status", "open"),
                r.get("created_by", ""),
                r.get("fixed_by", ""),
                r.get("fixed_at"),
                r.get("opisProblem_en", ""),
                r.get("opisNaprawa_en", ""),
                r.get("opisProblem_de", ""),
                r.get("opisNaprawa_de", ""),
                r.get("updated_at") or r.get("created", _dt.now().isoformat(timespec="seconds"))
            ))
            if cursor.rowcount > 0:
                imported_count += 1

        if lists:
            cursor.execute("SELECT value FROM lists WHERE key = 'lists'")
            existing_row = cursor.fetchone()
            if existing_row and mode == "merge":
                try:
                    cur_lists = json.loads(existing_row["value"])
                    for k, v in lists.items():
                        if isinstance(v, list):
                            cur_arr = cur_lists.setdefault(k, [])
                            for item in v:
                                if item not in cur_arr:
                                    cur_arr.append(item)
                        elif isinstance(v, dict):
                            cur_dict = cur_lists.setdefault(k, {})
                            for sub_k, sub_v in v.items():
                                if isinstance(sub_v, list):
                                    sub_arr = cur_dict.setdefault(sub_k, [])
                                    for item in sub_v:
                                        if item not in sub_arr:
                                            sub_arr.append(item)
                    lists = cur_lists
                except Exception:
                    pass
            cursor.execute(
                "INSERT OR REPLACE INTO lists (key, value) VALUES ('lists', ?)",
                (json.dumps(lists),)
            )

        conn.commit()
        checkpoint_wal(conn)
        return jsonify({"status": "ok", "imported": imported_count, "total": len(recs)})
    finally:
        conn.close()

# ═══════════════════════════════════════════════════════════════════
# WARIANTY ROZWIĄZAŃ (SOLUTIONS)
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/records/<rec_id>/solutions", methods=["GET"])
def get_solutions(rec_id):
    """Zwraca listę wariantów rozwiązań dla danej usterki (bez danych zdjęć)."""
    conn = get_db_connection()
    rows = conn.execute(
        "SELECT id, record_id, numer, tytul, opis, tytul_en, opis_en, tytul_de, opis_de, created_by, created "
        "FROM solutions WHERE record_id=? ORDER BY numer ASC",
        (rec_id,)).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

@app.route("/api/records/<rec_id>/solutions", methods=["POST"])
def add_solution(rec_id):
    """Dodaje nowy wariant rozwiązania do usterki."""
    data = request.get_json() or {}
    conn = get_db_connection()
    # Wyznacz kolejny numer wariantu
    max_num = conn.execute(
        "SELECT COALESCE(MAX(numer), 0) FROM solutions WHERE record_id=?",
        (rec_id,)).fetchone()[0]
    sol_id = str(_uuid.uuid4())
    lang = _app_lang()
    tytul_typed = data.get("tytul", "").strip() or smsg("variantN", n=max_num + 1)
    tytul, tytul_en, tytul_de = _sync_lang_fields(tytul_typed, lang)
    opis, opis_en, opis_de = _sync_lang_fields(data.get("opis", ""), lang)
    created_by = (data.get("created_by") or "").strip()
    if not created_by:
        token = request.headers.get("Authorization", "").replace("Bearer ", "").strip()
        if token:
            u_row = conn.execute("""
                SELECT u.full_name, u.username FROM users u
                JOIN auth_tokens t ON t.user_id = u.id
                WHERE t.token = ? AND t.expires_at > ? ORDER BY u.id
            """, (token, _dt.now().isoformat())).fetchone()
            if u_row:
                created_by = u_row["full_name"] or u_row["username"] or ""
        if not created_by:
            created_by = "Technik"

    now_str = _dt.now().isoformat(timespec="seconds")

    conn.execute("""
        INSERT INTO solutions (id, record_id, numer, tytul, opis, created_by, created, tytul_en, opis_en, tytul_de, opis_de, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        sol_id, rec_id, max_num + 1, tytul,
        opis,
        created_by,
        now_str,
        tytul_en,
        opis_en,
        tytul_de,
        opis_de,
        now_str
    ))
    conn.commit()
    checkpoint_wal(conn)
    conn.close()
    return jsonify({
        "id": sol_id,
        "numer": max_num + 1,
        "tytul": tytul,
        "tytul_en": tytul_en,
        "opis_en": opis_en,
        "tytul_de": tytul_de,
        "opis_de": opis_de,
        "created_by": created_by,
        "created": now_str
    }), 201

@app.route("/api/solutions/<sol_id>", methods=["PUT"])
def update_solution(sol_id):
    """Edytuje tytuł, opis i opcjonalnie autora wariantu rozwiązania."""
    data = request.get_json() or {}
    created_by = data.get("created_by")
    lang = _app_lang()

    conn = get_db_connection()
    old = conn.execute(
        "SELECT tytul, opis, tytul_en, opis_en, tytul_de, opis_de FROM solutions WHERE id=?",
        (sol_id,)).fetchone()

    if "tytul" in data:
        tytul, tytul_en, tytul_de = _sync_lang_fields(
            data.get("tytul", "").strip(), lang,
            old["tytul"] if old else "", old["tytul_en"] if old else "", old["tytul_de"] if old else "")
    else:
        tytul = old["tytul"] if old else ""
        tytul_en = old["tytul_en"] if old else ""
        tytul_de = old["tytul_de"] if old else ""
    if "opis" in data:
        opis, opis_en, opis_de = _sync_lang_fields(
            data.get("opis", ""), lang,
            old["opis"] if old else "", old["opis_en"] if old else "", old["opis_de"] if old else "")
    else:
        opis = old["opis"] if old else ""
        opis_en = old["opis_en"] if old else ""
        opis_de = old["opis_de"] if old else ""

    now_upd = _dt.now().isoformat(timespec="seconds")
    if created_by is not None:
        conn.execute("""
            UPDATE solutions SET tytul=?, opis=?, tytul_en=?, opis_en=?, tytul_de=?, opis_de=?, created_by=?, updated_at=? WHERE id=?
        """, (tytul, opis, tytul_en, opis_en, tytul_de, opis_de, str(created_by).strip(), now_upd, sol_id))
    else:
        conn.execute("""
            UPDATE solutions SET tytul=?, opis=?, tytul_en=?, opis_en=?, tytul_de=?, opis_de=?, updated_at=? WHERE id=?
        """, (tytul, opis, tytul_en, opis_en, tytul_de, opis_de, now_upd, sol_id))
    conn.commit()
    checkpoint_wal(conn)
    conn.close()
    return jsonify({"status": "ok", "tytul": tytul, "opis": opis,
                    "tytul_en": tytul_en, "opis_en": opis_en,
                    "tytul_de": tytul_de, "opis_de": opis_de,
                    "created_by": created_by})

@app.route("/api/solutions/<sol_id>", methods=["DELETE"])
def delete_solution(sol_id):
    """Usuwa wariant rozwiązania wraz z jego zdjęciami i dokumentami."""
    conn = get_db_connection()
    cur = conn.cursor()
    _mark_deleted(cur, "solutions", sol_id)
    for r2 in cur.execute("SELECT id FROM solution_photos WHERE solution_id=?", (sol_id,)).fetchall():
        _mark_deleted(cur, "solution_photos", r2["id"])
    for r2 in cur.execute("SELECT id FROM solution_documents WHERE solution_id=?", (sol_id,)).fetchall():
        _mark_deleted(cur, "solution_documents", r2["id"])
    conn.execute("DELETE FROM solution_photos WHERE solution_id=?", (sol_id,))
    conn.execute("DELETE FROM solution_documents WHERE solution_id=?", (sol_id,))
    conn.execute("DELETE FROM solutions WHERE id=?", (sol_id,))
    conn.commit()
    checkpoint_wal(conn)
    conn.close()
    return jsonify({"status": "ok"})

@app.route("/api/solutions/<sol_id>/photos", methods=["GET"])
def get_solution_photos(sol_id):
    """Zwraca listę metadanych zdjęć wariantu (bez danych binarnych)."""
    conn = get_db_connection()
    rows = conn.execute(
        "SELECT id, filename, created FROM solution_photos WHERE solution_id=? ORDER BY created",
        (sol_id,)).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

@app.route("/api/solutions/<sol_id>/photos", methods=["POST"])
def add_solution_photo(sol_id):
    """Dodaje zdjęcie do wariantu rozwiązania."""
    data = request.get_json() or {}
    conn = get_db_connection()
    count = conn.execute(
        "SELECT COUNT(*) FROM solution_photos WHERE solution_id=?", (sol_id,)).fetchone()[0]
    if count >= 6:
        conn.close()
        return jsonify({"error": smsg("maxPhotosVariant")}), 400
    photo_id = str(_uuid.uuid4())
    raw = base64.b64decode(data.get("data", ""))
    img_data = optimize_image_bytes(raw)
    conn.execute(
        "INSERT INTO solution_photos (id, solution_id, filename, data, created) VALUES (?,?,?,?,?)",
        (photo_id, sol_id, data.get("filename", "foto.jpg"),
         img_data, _dt.now().isoformat(timespec="seconds")))
    conn.commit()
    checkpoint_wal(conn)
    conn.close()
    return jsonify({"id": photo_id}), 201

@app.route("/api/solution-photos/<photo_id>", methods=["GET"])
def get_solution_photo(photo_id):
    """Zwraca dane binarne (base64) jednego zdjęcia wariantu."""
    conn = get_db_connection()
    row = conn.execute(
        "SELECT filename, data FROM solution_photos WHERE id=?", (photo_id,)).fetchone()
    conn.close()
    if not row:
        return jsonify({"error": smsg("notFound")}), 404
    return jsonify({"filename": row["filename"],
                    "data": base64.b64encode(row["data"]).decode()})

@app.route("/api/solution-photos/<photo_id>", methods=["DELETE"])
def delete_solution_photo(photo_id):
    """Usuwa zdjęcie wariantu rozwiązania."""
    conn = get_db_connection()
    _mark_deleted(conn.cursor(), "solution_photos", photo_id)
    conn.execute("DELETE FROM solution_photos WHERE id=?", (photo_id,))
    conn.commit()
    checkpoint_wal(conn)
    conn.close()
    return jsonify({"status": "ok"})

# ═══════════════════════════════════════════════════════════════════
# DOKUMENTY WARIANTÓW ROZWIĄZAŃ (SOLUTION DOCUMENTS)
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/solutions/<sol_id>/documents", methods=["GET"])
def get_solution_documents(sol_id):
    """Zwraca listę metadanych dokumentów wariantu (bez BLOB)."""
    conn = get_db_connection()
    rows = conn.execute(
        "SELECT id, filename, filesize, created FROM solution_documents WHERE solution_id=? ORDER BY created",
        (sol_id,)).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

@app.route("/api/solutions/<sol_id>/documents", methods=["POST"])
def add_solution_document(sol_id):
    """Dodaje dokument (PDF, DOC itp.) do wariantu rozwiązania."""
    data = request.get_json() or {}
    conn = get_db_connection()
    count = conn.execute(
        "SELECT COUNT(*) FROM solution_documents WHERE solution_id=?", (sol_id,)).fetchone()[0]
    if count >= 6:
        conn.close()
        return jsonify({"error": smsg("maxDocsVariant")}), 400
    doc_id = str(_uuid.uuid4())
    raw = base64.b64decode(data.get("data", ""))
    conn.execute(
        "INSERT INTO solution_documents (id, solution_id, filename, filesize, data, created) VALUES (?,?,?,?,?,?)",
        (doc_id, sol_id, data.get("filename", "dokument.pdf"), len(raw),
         raw, _dt.now().isoformat(timespec="seconds")))
    conn.commit()
    checkpoint_wal(conn)
    conn.close()
    return jsonify({"id": doc_id}), 201

@app.route("/api/solution-documents/<doc_id>", methods=["GET"])
def get_solution_document(doc_id):
    """Zwraca zawartość binarną (base64) jednego dokumentu wariantu."""
    conn = get_db_connection()
    row = conn.execute(
        "SELECT filename, filesize, data FROM solution_documents WHERE id=?", (doc_id,)).fetchone()
    conn.close()
    if not row:
        return jsonify({"error": smsg("docNotFound")}), 404
    return jsonify({
        "filename": row["filename"],
        "filesize": row["filesize"],
        "data": base64.b64encode(row["data"]).decode()
    })

@app.route("/api/solution-documents/<doc_id>/thumb", methods=["GET"])
def get_solution_document_thumb(doc_id):
    """Zwraca miniaturkę JPG pierwszej strony PDF dla dokumentu wariantu."""
    conn = get_db_connection()
    row = conn.execute(
        "SELECT filename, data FROM solution_documents WHERE id=?", (doc_id,)).fetchone()
    conn.close()
    if not row:
        return smsg("notFound"), 404
    if row["filename"].lower().endswith(".pdf"):
        thumb = generate_pdf_thumb_bytes(row["data"])
        if thumb:
            return Response(thumb, mimetype="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})
    return smsg("noThumb"), 404

@app.route("/api/solution-documents/<doc_id>/raw", methods=["GET"])
def get_solution_document_raw(doc_id):
    """Zwraca bezpośredni strumień pliku (inline) dla wbudowanego podglądu PDF."""
    conn = get_db_connection()
    row = conn.execute(
        "SELECT filename, data FROM solution_documents WHERE id=?", (doc_id,)).fetchone()
    conn.close()
    if not row:
        return smsg("notFound"), 404
    fn = row["filename"]
    mimetype = "application/pdf" if fn.lower().endswith(".pdf") else "application/octet-stream"
    resp = Response(row["data"], mimetype=mimetype)
    resp.headers["Content-Disposition"] = f'inline; filename="{fn}"'
    return resp

@app.route("/api/solution-documents/<doc_id>/open", methods=["POST"])
def open_solution_document(doc_id):
    """Zapisuje dokument do pliku tymczasowego i otwiera go w domyślnej aplikacji Windows."""
    if _is_server_mode():
        return jsonify({"error": smsg("srvLocalOnly")}), 400
    conn = get_db_connection()
    row = conn.execute(
        "SELECT filename, data FROM solution_documents WHERE id=?", (doc_id,)).fetchone()
    conn.close()
    if not row:
        return jsonify({"error": smsg("fileNotFound")}), 404
    import tempfile
    temp_dir = Path(tempfile.gettempdir()) / "rejestr_usterek_docs"
    temp_dir.mkdir(parents=True, exist_ok=True)
    temp_file = temp_dir / row["filename"]
    temp_file.write_bytes(row["data"])
    try:
        if row["filename"].lower().endswith(".pdf"):
            ok, msg = zuken_service.open_pdf_in_system(str(temp_file), lang=_app_lang())
            if ok:
                return jsonify({"status": "ok", "path": str(temp_file), "message": msg})
        os.startfile(str(temp_file))
        return jsonify({"status": "ok", "path": str(temp_file)})
    except Exception as e:
        return jsonify({"error": smsg("openErr", v=e)}), 500

@app.route("/api/solution-documents/<doc_id>", methods=["DELETE"])
def delete_solution_document(doc_id):
    """Usuwa dokument wariantu rozwiązania."""
    conn = get_db_connection()
    _mark_deleted(conn.cursor(), "solution_documents", doc_id)
    conn.execute("DELETE FROM solution_documents WHERE id=?", (doc_id,))
    conn.commit()
    checkpoint_wal(conn)
    conn.close()
    return jsonify({"status": "ok"})


# ═══════════════════════════════════════════════════════════════════
# ZDJĘCIA (PHOTOS)
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/records/<rec_id>/photos", methods=["GET"])
def get_photos(rec_id):
    conn = get_db_connection()
    rows = conn.execute(
        "SELECT id, filename, created FROM photos WHERE record_id=? ORDER BY created",
        (rec_id,)).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

@app.route("/api/records/<rec_id>/photos", methods=["POST"])
def add_photo(rec_id):
    data = request.get_json() or {}
    conn = get_db_connection()
    count = conn.execute(
        "SELECT COUNT(*) FROM photos WHERE record_id=?", (rec_id,)).fetchone()[0]
    if count >= 6:
        conn.close()
        return jsonify({"error": smsg("maxPhotosDefect")}), 400
    photo_id = str(_uuid.uuid4())
    raw = base64.b64decode(data.get("data", ""))
    img_data = optimize_image_bytes(raw)
    conn.execute(
        "INSERT INTO photos (id, record_id, filename, data, created) VALUES (?,?,?,?,?)",
        (photo_id, rec_id, data.get("filename","foto.jpg"),
         img_data, _dt.now().isoformat(timespec="seconds")))
    conn.commit()
    checkpoint_wal(conn)
    conn.close()
    return jsonify({"id": photo_id}), 201

@app.route("/api/photos/<photo_id>", methods=["GET"])
def get_photo(photo_id):
    conn = get_db_connection()
    row = conn.execute("SELECT filename, data FROM photos WHERE id=?", (photo_id,)).fetchone()
    conn.close()
    if not row:
        return jsonify({"error": smsg("notFound")}), 404
    return jsonify({"filename": row["filename"],
                    "data": base64.b64encode(row["data"]).decode()})

@app.route("/api/photos/<photo_id>", methods=["DELETE"])
def delete_photo(photo_id):
    conn = get_db_connection()
    _mark_deleted(conn.cursor(), "photos", photo_id)
    conn.execute("DELETE FROM photos WHERE id=?", (photo_id,))
    conn.commit()
    checkpoint_wal(conn)
    conn.close()
    return jsonify({"status": "ok"})

@app.route("/api/admin/flush-db", methods=["POST"])
def api_admin_flush_db():
    """Wymusza natychmiastowe scalenie dziennika WAL (TRUNCATE) do pliku rejestr_usterek.db."""
    try:
        conn = get_db_connection()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        conn.close()
        return jsonify({
            "status": "success",
            "message": smsg("walMerged")
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/admin/optimize-photos", methods=["POST"])
def admin_optimize_photos():
    """Optymalizuje wszystkie istniejące zdjęcia w bazie (usterki i warianty) i odzyskuje miejsce (VACUUM)."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT id, filename, data FROM photos")
    rows_photos = cursor.fetchall()

    cursor.execute("SELECT id, filename, data FROM solution_photos")
    rows_sol_photos = cursor.fetchall()

    before_total = 0
    after_total = 0
    updated_count = 0

    for r in rows_photos:
        raw = r["data"]
        before_total += len(raw)
        optimized = optimize_image_bytes(raw)
        after_total += len(optimized)
        if len(optimized) < len(raw):
            cursor.execute("UPDATE photos SET data = ? WHERE id = ?", (optimized, r["id"]))
            updated_count += 1

    for r in rows_sol_photos:
        raw = r["data"]
        before_total += len(raw)
        optimized = optimize_image_bytes(raw)
        after_total += len(optimized)
        if len(optimized) < len(raw):
            cursor.execute("UPDATE solution_photos SET data = ? WHERE id = ?", (optimized, r["id"]))
            updated_count += 1

    conn.commit()
    conn.execute("VACUUM;")
    conn.close()

    total_photos = len(rows_photos) + len(rows_sol_photos)
    return jsonify({
        "status": "ok",
        "total_photos": total_photos,
        "updated_photos": updated_count,
        "before_mb": round(before_total / (1024 * 1024), 2),
        "after_mb": round(after_total / (1024 * 1024), 2),
        "saved_percent": round((1 - (after_total / max(1, before_total))) * 100, 1)
    })

# ═══════════════════════════════════════════════════════════════════
# DOKUMENTY (DOCUMENTS - PDF, RAPORTY VSWR, HVAC)
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/records/<rec_id>/documents", methods=["GET"])
def get_documents(rec_id):
    conn = get_db_connection()
    rows = conn.execute(
        "SELECT id, filename, filesize, created FROM documents WHERE record_id=? ORDER BY created",
        (rec_id,)).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

@app.route("/api/records/<rec_id>/documents", methods=["POST"])
def add_document(rec_id):
    data = request.get_json() or {}
    doc_id = str(_uuid.uuid4())
    raw = base64.b64decode(data.get("data", ""))
    conn = get_db_connection()
    conn.execute(
        "INSERT INTO documents (id, record_id, filename, filesize, data, created) VALUES (?,?,?,?,?,?)",
        (doc_id, rec_id, data.get("filename", "dokument"),
         len(raw), raw, _dt.now().isoformat(timespec="seconds")))
    conn.commit()
    conn.close()
    return jsonify({"id": doc_id, "filesize": len(raw)}), 201

@app.route("/api/documents/<doc_id>", methods=["GET"])
def get_document(doc_id):
    conn = get_db_connection()
    row = conn.execute(
        "SELECT filename, data FROM documents WHERE id=?", (doc_id,)).fetchone()
    conn.close()
    if not row:
        return jsonify({"error": smsg("notFound")}), 404
    return jsonify({"filename": row["filename"],
                    "data": base64.b64encode(row["data"]).decode()})

@app.route("/api/documents/<doc_id>/thumb", methods=["GET"])
def get_document_thumb(doc_id):
    """Zwraca miniaturkę JPG pierwszej strony PDF."""
    conn = get_db_connection()
    row = conn.execute(
        "SELECT filename, data FROM documents WHERE id=?", (doc_id,)).fetchone()
    conn.close()
    if not row:
        return smsg("notFound"), 404
    if row["filename"].lower().endswith(".pdf"):
        thumb = generate_pdf_thumb_bytes(row["data"])
        if thumb:
            return Response(thumb, mimetype="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})
    return smsg("noThumb"), 404

@app.route("/api/documents/<doc_id>/raw", methods=["GET"])
def get_document_raw(doc_id):
    """Zwraca bezpośredni strumień pliku dla wbudowanego podglądu PDF."""
    conn = get_db_connection()
    row = conn.execute(
        "SELECT filename, data FROM documents WHERE id=?", (doc_id,)).fetchone()
    conn.close()
    if not row:
        return smsg("notFound"), 404
    fn = row["filename"]
    mimetype = "application/pdf" if fn.lower().endswith(".pdf") else "application/octet-stream"
    resp = Response(row["data"], mimetype=mimetype)
    resp.headers["Content-Disposition"] = f'inline; filename="{fn}"'
    return resp

@app.route("/api/documents/<doc_id>/open", methods=["POST"])
def open_document(doc_id):
    """Zapisuje dokument do pliku tymczasowego i otwiera go w domyślnej aplikacji Windows."""
    if _is_server_mode():
        return jsonify({"error": smsg("srvLocalOnly")}), 400
    conn = get_db_connection()
    row = conn.execute(
        "SELECT filename, data FROM documents WHERE id=?", (doc_id,)).fetchone()
    conn.close()
    if not row:
        return jsonify({"error": smsg("fileNotFound")}), 404
    import tempfile
    temp_dir = Path(tempfile.gettempdir()) / "rejestr_usterek_docs"
    temp_dir.mkdir(parents=True, exist_ok=True)
    temp_file = temp_dir / row["filename"]
    temp_file.write_bytes(row["data"])
    try:
        if row["filename"].lower().endswith(".pdf"):
            ok, msg = zuken_service.open_pdf_in_system(str(temp_file), lang=_app_lang())
            if ok:
                return jsonify({"status": "ok", "path": str(temp_file), "message": msg})
        os.startfile(str(temp_file))
        return jsonify({"status": "ok", "path": str(temp_file)})
    except Exception as e:
        return jsonify({"error": smsg("openErr", v=e)}), 500

@app.route("/api/documents/<doc_id>", methods=["DELETE"])
def delete_document(doc_id):
    conn = get_db_connection()
    _mark_deleted(conn.cursor(), "documents", doc_id)
    conn.execute("DELETE FROM documents WHERE id=?", (doc_id,))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok"})



# ═══════════════════════════════════════════════════════════════════
# SYSTEM ZGŁOSZEŃ (TICKETY ECR/ECN) — tylko serwer centralny
# ═══════════════════════════════════════════════════════════════════

def _tickets_forbidden_resp():
    return jsonify({"error": smsg("ticketForbidden")}), 403

def _not_server_resp():
    return jsonify({"error": smsg("notServerMode")}), 403

@app.route("/api/tickets/meta", methods=["GET"])
def api_tickets_meta():
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    lang = _app_lang()
    types = []
    for tp in tickets_service.get_ticket_types():
        types.append({"key": tp["key"], "label": tp.get(lang) or tp.get("pl") or tp["key"]})
    depts = [tickets_service.dept_public(d) for d in tickets_service.list_departments(active_only=True)]
    return jsonify({
        "types": types,
        "priorities": list(tickets_service.PRIORITIES),
        "statuses": list(tickets_service.STATUSES),
        "departments": depts,
        "badges": tickets_service.badge_counts(user),
    })

@app.route("/api/tickets/projects", methods=["GET"])
def api_tickets_projects():
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    return jsonify({"projects": tickets_service.list_project_codes()})

@app.route("/api/tickets", methods=["GET"])
def api_tickets_list():
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    a = request.args
    status = a.get("status") or None
    if status and "," in status:
        status = [s for s in status.split(",") if s]
    mine = a.get("mine")
    assignee = a.get("assignee_id") or None
    watcher = a.get("watcher_id") or None
    created_by = a.get("created_by") or None
    if mine == "assignee":
        assignee = user["id"]
    elif mine == "watcher":
        watcher = user["id"]
    elif mine == "created":
        created_by = user["id"]
    rows = tickets_service.list_tickets(
        status=status,
        department=a.get("department") or None,
        type_key=a.get("type") or None,
        priority=a.get("priority") or None,
        assignee_id=assignee,
        watcher_id=watcher,
        created_by=created_by,
        project_ps=a.get("project_ps") or None,
        record_id=a.get("record_id") or None,
        q=a.get("q") or None,
        due_from=a.get("due_from") or None,
        due_to=a.get("due_to") or None,
        overdue=a.get("overdue") in ("1", "true"),
        summary=a.get("summary") in ("1", "true"),
    )
    # flagi uprawnień per wiersz (kanban drag&drop, akcje w UI) — czyste funkcje, bez zapytań
    for r in rows:
        mgr = tickets_service.is_manager_of(user, r["department"])
        r["can"] = {
            "edit": mgr,
            "assign": mgr,
            "delete": tickets_service.can_delete_ticket(user),
            "move_to": [tg for tg in tickets_service.TRANSITIONS.get(r["status"], ())
                        if tickets_service.can_move(user, r, tg)],
        }
    return jsonify({"tickets": rows})

@app.route("/api/tickets", methods=["POST"])
def api_tickets_create():
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    data = request.get_json() or {}
    title = (data.get("title") or "").strip()
    type_key = (data.get("type") or "").strip()
    department = (data.get("department") or "").strip()
    if not title or not type_key or not department:
        return jsonify({"error": smsg("ticketFieldsRequired")}), 400
    try:
        tk = tickets_service.create_ticket(
            user, title=title, type_key=type_key, department=department,
            description=(data.get("description") or "").strip(),
            project_ps=(data.get("project_ps") or "").strip(),
            record_id=(data.get("record_id") or "").strip())
    except ValueError as e:
        return jsonify({"error": smsg(str(e))}), 400
    notify_service.notify_new_in_dept(tk["id"], actor_name=user.get("full_name") or user.get("username") or "")
    return jsonify({"status": "success", "ticket": tk}), 201

@app.route("/api/tickets/<ticket_id>", methods=["GET"])
def api_tickets_get(ticket_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    tk = tickets_service.ticket_detail(ticket_id, user)
    if not tk:
        return jsonify({"error": smsg("notFound")}), 404
    return jsonify({"ticket": tk})

@app.route("/api/tickets/<ticket_id>", methods=["PUT"])
def api_tickets_update(ticket_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    tk = tickets_service.get_ticket(ticket_id)
    if not tk:
        return jsonify({"error": smsg("notFound")}), 404
    if not tickets_service.can_edit_ticket(user, tk):
        return _tickets_forbidden_resp()
    data = request.get_json() or {}
    fields = {k: (data.get(k) or "").strip() if isinstance(data.get(k), str) else data.get(k)
              for k in ("title", "description", "type", "department", "project_ps", "record_id")
              if k in data}
    # walidacja typu/działu przy zmianie
    if "type" in fields and fields["type"] not in tickets_service.get_type_keys():
        return jsonify({"error": smsg("badTicketType")}), 400
    if "department" in fields:
        dept = tickets_service.get_department(fields["department"])
        if not dept or not dept["is_active"]:
            return jsonify({"error": smsg("deptRequired")}), 400
        # zmiana działu — tylko ticket admin może przenosić między działami
        if fields["department"] != tk["department"] and not tickets_service.is_ticket_admin(user):
            return _tickets_forbidden_resp()
    if not fields.get("title", tk["title"]):
        return jsonify({"error": smsg("ticketFieldsRequired")}), 400
    result = tickets_service.update_ticket(
        user, ticket_id, fields, expected_updated_at=data.get("updated_at") or None)
    if isinstance(result, tuple) and result and result[0] == "conflict":
        return jsonify({"error": smsg("ticketConflict"), "conflict": True}), 409
    return jsonify({"status": "success", "ticket": result})

@app.route("/api/tickets/<ticket_id>", methods=["DELETE"])
def api_tickets_delete(ticket_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    # Kasowanie ticketów — WYŁĄCZNIE admin Systemu Zgłoszeń (nie admin rejestru!)
    if not _require_ticket_admin(user):
        return jsonify({"error": smsg("ticketAdminRequired")}), 403
    if not tickets_service.get_ticket(ticket_id):
        return jsonify({"error": smsg("notFound")}), 404
    tickets_service.delete_ticket(ticket_id)
    return jsonify({"status": "ok"})

@app.route("/api/tickets/<ticket_id>/status", methods=["PATCH"])
def api_tickets_status(ticket_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    data = request.get_json() or {}
    target = (data.get("status") or "").strip()
    if target not in tickets_service.STATUSES:
        return jsonify({"error": smsg("badStatusTransition")}), 400
    tk, err = tickets_service.set_status(
        user, ticket_id, target, reason=(data.get("reason") or "").strip())
    if err:
        code = 404 if err == "notFound" else 403 if err == "ticketForbidden" else 400
        return jsonify({"error": smsg(err)}), code
    return jsonify({"status": "success", "ticket": tk})

@app.route("/api/tickets/<ticket_id>/assign", methods=["PATCH"])
def api_tickets_assign(ticket_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    data = request.get_json() or {}
    tk, err = tickets_service.assign_ticket(
        user, ticket_id,
        assignee_id=data["assignee_id"] if "assignee_id" in data else None,
        due_date=data["due_date"] if "due_date" in data else None,
        priority=data["priority"] if "priority" in data else None)
    if err:
        code = 404 if err == "notFound" else 403 if err == "ticketForbidden" else 400
        return jsonify({"error": smsg(err)}), code
    if "assignee_id" in data and data["assignee_id"]:
        notify_service.notify_assignment(ticket_id, actor_name=user.get("full_name") or user.get("username") or "")
    return jsonify({"status": "success", "ticket": tk})

@app.route("/api/tickets/<ticket_id>/watch", methods=["POST"])
def api_tickets_watch(ticket_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    if not tickets_service.get_ticket(ticket_id):
        return jsonify({"error": smsg("notFound")}), 404
    watching = tickets_service.toggle_watcher(user, ticket_id)
    return jsonify({"status": "ok", "watching": watching})

@app.route("/api/tickets/<ticket_id>/comments", methods=["GET"])
def api_tickets_comments_list(ticket_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    return jsonify({"comments": tickets_service.get_comments(ticket_id)})

@app.route("/api/tickets/<ticket_id>/comments", methods=["POST"])
def api_tickets_comments_add(ticket_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    data = request.get_json() or {}
    body = (data.get("body") or "").strip()
    if not body:
        return jsonify({"error": smsg("fieldRequired", v="body")}), 400
    if not tickets_service.get_ticket(ticket_id):
        return jsonify({"error": smsg("notFound")}), 404
    cid = tickets_service.add_comment(user, ticket_id, body)
    return jsonify({"status": "ok", "id": cid}), 201

@app.route("/api/tickets/comments/<comment_id>", methods=["DELETE"])
def api_tickets_comment_delete(comment_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    res = tickets_service.delete_comment(user, comment_id)
    if res == "not_found":
        return jsonify({"error": smsg("notFound")}), 404
    if res == "forbidden":
        return _tickets_forbidden_resp()
    return jsonify({"status": "ok"})

# ── Załączniki ticketów (zdjęcia + dokumenty) ──────────────────────────────

@app.route("/api/tickets/<ticket_id>/photos", methods=["POST"])
def api_tickets_photo_add(ticket_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    if not tickets_service.get_ticket(ticket_id):
        return jsonify({"error": smsg("notFound")}), 404
    data = request.get_json() or {}
    photo_id = str(_uuid.uuid4())
    raw = base64.b64decode(data.get("data", ""))
    img_data = optimize_image_bytes(raw)
    conn = get_db_connection()
    conn.execute(
        "INSERT INTO ticket_photos (id, ticket_id, filename, data, created) VALUES (?,?,?,?,?)",
        (photo_id, ticket_id, data.get("filename", "foto.jpg"),
         img_data, _dt.now().isoformat(timespec="seconds")))
    conn.commit()
    conn.close()
    return jsonify({"id": photo_id}), 201

@app.route("/api/ticket-photos/<photo_id>", methods=["GET"])
def api_ticket_photo_get(photo_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    conn = get_db_connection()
    row = conn.execute("SELECT filename, data FROM ticket_photos WHERE id=?", (photo_id,)).fetchone()
    conn.close()
    if not row:
        return jsonify({"error": smsg("notFound")}), 404
    return jsonify({"filename": row["filename"],
                    "data": base64.b64encode(row["data"]).decode()})

@app.route("/api/ticket-photos/<photo_id>/raw", methods=["GET"])
def api_ticket_photo_raw(photo_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    conn = get_db_connection()
    row = conn.execute("SELECT data FROM ticket_photos WHERE id=?", (photo_id,)).fetchone()
    conn.close()
    if not row:
        return smsg("notFound"), 404
    resp = Response(row["data"], mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp

@app.route("/api/ticket-photos/<photo_id>", methods=["DELETE"])
def api_ticket_photo_delete(photo_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    conn = get_db_connection()
    row = conn.execute("SELECT ticket_id FROM ticket_photos WHERE id=?", (photo_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"error": smsg("notFound")}), 404
    tk = tickets_service.get_ticket(row["ticket_id"])
    if not (tk and tickets_service.can_edit_ticket(user, tk)):
        conn.close()
        return _tickets_forbidden_resp()
    conn.execute("DELETE FROM ticket_photos WHERE id=?", (photo_id,))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok"})

@app.route("/api/tickets/<ticket_id>/documents", methods=["POST"])
def api_tickets_doc_add(ticket_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    if not tickets_service.get_ticket(ticket_id):
        return jsonify({"error": smsg("notFound")}), 404
    data = request.get_json() or {}
    doc_id = str(_uuid.uuid4())
    raw = base64.b64decode(data.get("data", ""))
    conn = get_db_connection()
    conn.execute(
        "INSERT INTO ticket_documents (id, ticket_id, filename, filesize, data, created) VALUES (?,?,?,?,?,?)",
        (doc_id, ticket_id, data.get("filename", "dokument"),
         len(raw), raw, _dt.now().isoformat(timespec="seconds")))
    conn.commit()
    conn.close()
    return jsonify({"id": doc_id, "filesize": len(raw)}), 201

@app.route("/api/ticket-documents/<doc_id>", methods=["GET"])
def api_ticket_doc_get(doc_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    conn = get_db_connection()
    row = conn.execute(
        "SELECT filename, data FROM ticket_documents WHERE id=?", (doc_id,)).fetchone()
    conn.close()
    if not row:
        return jsonify({"error": smsg("notFound")}), 404
    return jsonify({"filename": row["filename"],
                    "data": base64.b64encode(row["data"]).decode()})

@app.route("/api/ticket-documents/<doc_id>/raw", methods=["GET"])
def api_ticket_doc_raw(doc_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    conn = get_db_connection()
    row = conn.execute(
        "SELECT filename, data FROM ticket_documents WHERE id=?", (doc_id,)).fetchone()
    conn.close()
    if not row:
        return smsg("notFound"), 404
    fn = row["filename"]
    mimetype = "application/pdf" if fn.lower().endswith(".pdf") else "application/octet-stream"
    resp = Response(row["data"], mimetype=mimetype)
    resp.headers["Content-Disposition"] = f'inline; filename="{fn}"'
    return resp

@app.route("/api/ticket-documents/<doc_id>", methods=["DELETE"])
def api_ticket_doc_delete(doc_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    conn = get_db_connection()
    row = conn.execute("SELECT ticket_id FROM ticket_documents WHERE id=?", (doc_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"error": smsg("notFound")}), 404
    tk = tickets_service.get_ticket(row["ticket_id"])
    if not (tk and tickets_service.can_edit_ticket(user, tk)):
        conn.close()
        return _tickets_forbidden_resp()
    conn.execute("DELETE FROM ticket_documents WHERE id=?", (doc_id,))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok"})

# ── Działy (administracja — ticket_admin) ──────────────────────────────────

@app.route("/api/departments", methods=["GET"])
def api_departments_list():
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    include_inactive = _require_ticket_admin(user) and request.args.get("all") in ("1", "true")
    depts = tickets_service.list_departments(active_only=not include_inactive)
    if not _require_ticket_admin(user):
        depts = [tickets_service.dept_public(d) for d in depts]
    return jsonify({"departments": depts})

@app.route("/api/departments", methods=["POST"])
def api_departments_create():
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    if not _require_ticket_admin(user):
        return jsonify({"error": smsg("ticketAdminRequired")}), 403
    data = request.get_json() or {}
    key = (data.get("key") or "").strip().lower()
    name = (data.get("name") or "").strip()
    if not key or not name:
        return jsonify({"error": smsg("deptFieldsRequired")}), 400
    if not re.match(r"^[a-z0-9_]+$", key):
        return jsonify({"error": smsg("deptFieldsRequired")}), 400
    if tickets_service.get_department(key):
        return jsonify({"error": smsg("deptExists", v=key)}), 409
    did = tickets_service.create_department(
        key, name, color=(data.get("color") or "").strip() or "#2563eb",
        webhook_url=(data.get("webhook_url") or "").strip(),
        notify_new=1 if data.get("notify_new") else 0)
    return jsonify({"status": "ok", "id": did}), 201

@app.route("/api/departments/<dept_id>", methods=["PUT"])
def api_departments_update(dept_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    if not _require_ticket_admin(user):
        return jsonify({"error": smsg("ticketAdminRequired")}), 403
    data = request.get_json() or {}
    fields = {}
    for k in ("name", "color", "webhook_url"):
        if k in data:
            fields[k] = (data.get(k) or "").strip()
    for k in ("notify_new", "is_active"):
        if k in data:
            fields[k] = 1 if data.get(k) else 0
    if not tickets_service.update_department(dept_id, **fields):
        return jsonify({"error": smsg("notFound")}), 404
    return jsonify({"status": "ok"})

@app.route("/api/departments/<dept_id>", methods=["DELETE"])
def api_departments_delete(dept_id):
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    if not _require_ticket_admin(user):
        return jsonify({"error": smsg("ticketAdminRequired")}), 403
    res = tickets_service.delete_department(dept_id)
    if res == "not_found":
        return jsonify({"error": smsg("notFound")}), 404
    if res == "in_use":
        return jsonify({"error": smsg("deptInUse")}), 409
    return jsonify({"status": "ok"})

# ── Administracja zgłoszeń: pola zgłoszeniowe użytkowników + konta operatorów ─

@app.route("/api/tickets/export", methods=["GET"])
def api_tickets_export():
    """CSV zgłoszeń wg filtrów jak na liście (UTF-8 BOM, ';')."""
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    a = request.args
    status = a.get("status") or None
    if status and "," in status:
        status = [s for s in status.split(",") if s]
    mine = a.get("mine")
    assignee = a.get("assignee_id") or None
    watcher = a.get("watcher_id") or None
    created_by = a.get("created_by") or None
    if mine == "assignee":
        assignee = user["id"]
    elif mine == "watcher":
        watcher = user["id"]
    elif mine == "created":
        created_by = user["id"]
    rows = tickets_service.list_tickets(
        status=status,
        department=a.get("department") or None,
        type_key=a.get("type") or None,
        priority=a.get("priority") or None,
        assignee_id=assignee,
        watcher_id=watcher,
        created_by=created_by,
        project_ps=a.get("project_ps") or None,
        record_id=a.get("record_id") or None,
        q=a.get("q") or None,
        due_from=a.get("due_from") or None,
        due_to=a.get("due_to") or None,
        overdue=a.get("overdue") in ("1", "true"),
        summary=False,
    )
    types = {tp["key"]: tp for tp in tickets_service.get_ticket_types()}
    depts = {d["key"]: d for d in tickets_service.list_departments(active_only=False)}
    import csv, io as _io
    buf = _io.StringIO()
    w = csv.writer(buf, delimiter=";")
    lang = _app_lang()
    headers = {
        "pl": ["Numer", "Typ", "Tytuł", "Dział", "Status", "Priorytet",
               "Wykonawca", "Termin", "Projekt", "Zgłosił", "Utworzono",
               "Zamknięto", "Opis"],
        "en": ["Number", "Type", "Title", "Department", "Status", "Priority",
               "Assignee", "Due date", "Project", "Reported by", "Created",
               "Closed", "Description"],
        "de": ["Nummer", "Typ", "Titel", "Abteilung", "Status", "Priorität",
               "Bearbeiter", "Frist", "Projekt", "Gemeldet von", "Erstellt",
               "Geschlossen", "Beschreibung"],
    }
    status_lbl = {
        "pl": {"new": "Nowy", "in_progress": "W realizacji", "verification": "Weryfikacja",
               "closed": "Zamknięty", "rejected": "Odrzucony", "on_hold": "Wstrzymany"},
        "en": {"new": "New", "in_progress": "In progress", "verification": "Verification",
               "closed": "Closed", "rejected": "Rejected", "on_hold": "On hold"},
        "de": {"new": "Neu", "in_progress": "In Bearbeitung", "verification": "Prüfung",
               "closed": "Geschlossen", "rejected": "Abgelehnt", "on_hold": "Angehalten"},
    }
    w.writerow(headers.get(lang, headers["pl"]))
    sl = status_lbl.get(lang, status_lbl["pl"])
    for r in rows:
        tp = types.get(r["type"], {})
        dp = depts.get(r["department"], {})
        type_lbl = tp.get(lang) or tp.get("pl") or tp.get("label") or r["type"]
        w.writerow([
            r["number"], type_lbl, r["title"],
            dp.get("name") or r["department"], sl.get(r["status"], r["status"]),
            r["priority"], r.get("assignee_name") or "", r.get("due_date") or "",
            r.get("project_ps") or "", r.get("creator_name") or "",
            (r.get("created") or "")[:16], (r.get("closed_at") or "")[:16],
            (r.get("description") or "").replace(chr(10), " ").replace(chr(13), " ").strip(),
        ])
    data = buf.getvalue().encode("utf-8-sig")
    return Response(data, mimetype="text/csv", headers={
        "Content-Disposition": 'attachment; filename="zgloszenia.csv"'})


@app.route("/api/tickets/webhook-test", methods=["POST"])
def api_tickets_webhook_test():
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    if not user.get("is_ticket_admin"):
        return jsonify({"error": smsg("ticketAdminRequired")}), 403
    data = request.get_json() or {}
    url = (data.get("url") or "").strip()
    if not url and data.get("user_id"):
        conn = get_db_connection()
        row = conn.execute("SELECT teams_webhook FROM users WHERE id = ?", (data["user_id"],)).fetchone()
        conn.close()
        url = (row[0] if row else "") or ""
    if not url and data.get("dept_key"):
        conn = get_db_connection()
        row = conn.execute("SELECT webhook_url FROM departments WHERE key = ?", (data["dept_key"],)).fetchone()
        conn.close()
        url = (row[0] if row else "") or ""
    if not url:
        return jsonify({"error": smsg("fieldRequired", v="url")}), 400
    ok, info = notify_service.send_test(url, user.get("full_name") or user.get("username") or "")
    return jsonify({"ok": ok, "info": info})


@app.route("/api/tickets/public-url", methods=["GET", "PUT"])
def api_tickets_public_url():
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    if request.method == "GET":
        conn = get_db_connection()
        row = conn.execute(
            "SELECT value FROM app_state WHERE key = 'tickets_public_url'").fetchone()
        conn.close()
        return jsonify({"url": row[0] if row else ""})
    if not user.get("is_ticket_admin"):
        return jsonify({"error": smsg("ticketAdminRequired")}), 403
    data = request.get_json() or {}
    url = (data.get("url") or "").strip().rstrip("/")
    conn = get_db_connection()
    cur = conn.execute("UPDATE app_state SET value = ? WHERE key = 'tickets_public_url'", (url,))
    if cur.rowcount == 0:
        conn.execute("INSERT INTO app_state (key, value) VALUES ('tickets_public_url', ?)", (url,))
    conn.commit()
    conn.close()
    return jsonify({"status": "success", "url": url})


@app.route("/api/tickets/digest-now", methods=["POST"])
def api_tickets_digest_now():
    """Ręczne wyzwolenie digestu zaległości (ticket admin, testy)."""
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    if not user.get("is_ticket_admin"):
        return jsonify({"error": smsg("ticketAdminRequired")}), 403
    sent = notify_service.overdue_digest(force=True)
    return jsonify({"status": "success", "sent": sent})


@app.route("/api/tickets/users", methods=["GET"])
def api_tickets_users_list():
    """Lista użytkowników z polami zgłoszeniowymi — dla panelu admina zgłoszeń."""
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    if not _require_ticket_admin(user):
        return jsonify({"error": smsg("ticketAdminRequired")}), 403
    conn = get_db_connection()
    rows = conn.execute("""
        SELECT id, username, full_name, email, role, is_active, department, is_manager, teams_webhook, is_ticket_admin
        FROM users ORDER BY full_name ASC, username ASC
    """).fetchall()
    conn.close()
    # webhook jest poufny — zwracamy tylko informację czy jest ustawiony
    out = []
    for r in rows:
        d = dict(r)
        d["has_webhook"] = bool(d.get("teams_webhook"))
        d.pop("teams_webhook", None)
        out.append(d)
    return jsonify({"users": out})

@app.route("/api/tickets/users/<user_id>", methods=["PATCH"])
def api_tickets_user_patch(user_id):
    """Edycja WYŁĄCZNIE pól zgłoszeniowych użytkownika (admin zgłoszeń)."""
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    if not _require_ticket_admin(user):
        return jsonify({"error": smsg("ticketAdminRequired")}), 403
    data = request.get_json() or {}
    sets, params = [], []
    if "department" in data:
        dept_key = (data.get("department") or "").strip()
        if dept_key and not tickets_service.get_department(dept_key):
            return jsonify({"error": smsg("deptRequired")}), 400
        sets.append("department = ?")
        params.append(dept_key)
    if "is_manager" in data:
        sets.append("is_manager = ?")
        params.append(1 if data.get("is_manager") else 0)
    if "teams_webhook" in data:
        sets.append("teams_webhook = ?")
        params.append((data.get("teams_webhook") or "").strip())
    if "is_ticket_admin" in data:
        # zabezpieczenie: nie odbieraj sobie flagi jako ostatnia deska ratunku
        if user["id"] == user_id and not data.get("is_ticket_admin"):
            return jsonify({"error": smsg("cantSelfDemote")}), 400
        sets.append("is_ticket_admin = ?")
        params.append(1 if data.get("is_ticket_admin") else 0)
    if not sets:
        return jsonify({"error": smsg("fieldRequired", v="fields")}), 400
    params.append(user_id)
    conn = get_db_connection()
    conn.execute(f"UPDATE users SET {', '.join(sets)} WHERE id = ?", tuple(params))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok"})

@app.route("/api/tickets/operators", methods=["POST"])
def api_tickets_operator_create():
    """Zakładanie kont operatorów (rola wymuszona) przez admina zgłoszeń."""
    if not _require_server_mode():
        return _not_server_resp()
    user = get_current_user()
    if not user:
        return jsonify({"error": smsg("sessionExpired")}), 401
    if not _require_ticket_admin(user):
        return jsonify({"error": smsg("ticketAdminRequired")}), 403
    data = request.get_json() or {}
    if (data.get("role") or "operator") != "operator":
        return jsonify({"error": smsg("operatorRoleOnly")}), 403
    username = (data.get("username") or "").strip().lower()
    full_name = (data.get("full_name") or "").strip()
    email = (data.get("email") or "").strip()
    password = data.get("password", "")
    if not username or not full_name:
        return jsonify({"error": smsg("userFieldsRequired")}), 400
    if not password or len(password) < 4:
        return jsonify({"error": smsg("pwTooShort")}), 400
    new_id = str(_uuid.uuid4())
    pw_hash, salt = hash_password(password)
    conn = get_db_connection()
    try:
        conn.execute("""
            INSERT INTO users (id, username, password_hash, salt, full_name, email, phone, role, is_active, must_change_password, is_dev, created_at)
            VALUES (?, ?, ?, ?, ?, ?, '', 'operator', 1, 1, 0, ?)
        """, (new_id, username, pw_hash, salt, full_name, email,
              _dt.now().isoformat(timespec="seconds")))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({"error": smsg("userExists", v=username)}), 409
    conn.close()
    return jsonify({"status": "ok", "id": new_id}), 201


# ═══════════════════════════════════════════════════════════════════
# ENDPOINTY ZUKEN E3 I LOKALNEGO ASYSTENTA DIAGNOSTYCZNEGO
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/zuken/projects", methods=["GET"])
def api_zuken_projects():
    """Zwraca listę zaimportowanych schematów/projektów Zuken E3 oraz ich rewizji."""
    try:
        conn = zuken_service.get_db()
        cur = conn.cursor()
        cur.execute("""
            SELECT id, filename, project_name, client, ps_codes, revision_date, revision_name, total_connections, imported_at, is_active, notes
            FROM zuken_projects
            ORDER BY revision_date DESC, id DESC;
        """)
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
        return jsonify({"projects": rows})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/sync", methods=["POST"])
def api_zuken_sync():
    """Skanuje katalog Baza wiedzy i synchronizuje pliki XLSX oraz PDF ze schematami."""
    try:
        res = zuken_service.sync_all_knowledge_base(lang=_app_lang())
        return jsonify(res)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _valid_ps_code(ps_code):
    """Numer PS może zawierać tylko litery, cyfry, '-' i '_' (blokuje path traversal)."""
    return bool(ps_code) and len(ps_code) <= 32 and all(c.isalnum() or c in "-_" for c in ps_code)


@app.route("/api/zuken/kb/<ps_code>/files", methods=["GET"])
def api_zuken_kb_files(ps_code):
    """Zwraca listę kontrolną plików Bazy wiedzy wymaganych przez Asystenta Zuken dla danego PS."""
    try:
        return jsonify(zuken_service.get_ps_kb_files_status(ps_code, lang=_app_lang()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/kb/status-all", methods=["GET"])
def api_zuken_kb_status_all():
    """Lekki stan synchronizacji Bazy wiedzy wszystkich projektów PS (baner/kropka statusu w UI)."""
    try:
        return jsonify({"projects": zuken_service.get_kb_sync_overview()})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/kb/<ps_code>/upload", methods=["POST"])
def api_zuken_kb_upload(ps_code):
    """Zapisuje przesłany plik (.xlsx/.pdf/.e3s/.html) do folderu Bazy wiedzy danego PS."""
    lang = _app_lang()
    ps = (ps_code or "").strip().upper()
    if not _valid_ps_code(ps):
        return jsonify({"error": zuken_service.zsmsg("kbBadPs", lang, v=ps_code)}), 400
    if "file" not in request.files:
        return jsonify({"error": zuken_service.zsmsg("kbNoUpload", lang)}), 400

    f = request.files["file"]
    filename = os.path.basename(f.filename or "").strip()
    if not filename:
        return jsonify({"error": zuken_service.zsmsg("kbNoUpload", lang)}), 400

    ext = os.path.splitext(filename)[1].lower()
    if ext not in zuken_service.KB_ALLOWED_EXTENSIONS:
        return jsonify({"error": zuken_service.zsmsg("kbBadExt", lang, v=filename)}), 400

    # Opcjonalny podfolder-kategoria (np. 'Dokumentacje urzadzen' dla manuali).
    # Sanityzacja: tylko jeden poziom, bez separatorów i '..'.
    subdir = (request.form.get("subdir") or "").strip()
    if subdir and (subdir in (".", "..") or "/" in subdir or "\\" in subdir):
        return jsonify({"error": zuken_service.zsmsg("kbBadSubdir", lang, v=subdir)}), 400

    try:
        kb_dir = zuken_service._kb_dir_for_ps(ps)
        if subdir:
            kb_dir = os.path.join(kb_dir, subdir)
        os.makedirs(kb_dir, exist_ok=True)
        dest = os.path.join(kb_dir, filename)
        f.save(dest)
        return jsonify({
            "status": "success",
            "filename": filename,
            "type": zuken_service._kb_classify_file(filename),
            "size": os.path.getsize(dest)
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/kb/<ps_code>/move", methods=["POST"])
def api_zuken_kb_move(ps_code):
    """Przenosi plik projektu do podfolderu (domyślnie dokumentacja urządzeń) bez usuwania."""
    lang = _app_lang()
    ps = (ps_code or "").strip().upper()
    if not _valid_ps_code(ps):
        return jsonify({"error": zuken_service.zsmsg("kbBadPs", lang, v=ps_code)}), 400
    data = request.get_json(silent=True) or {}
    try:
        res = zuken_service.kb_move_file(ps, data.get("path") or "",
                                         data.get("subdir") or zuken_service.KB_MANUAL_SUBDIR, lang=lang)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return (jsonify(res), 200) if res.get("status") == "success" else (jsonify(res), 400)


@app.route("/api/zuken/kb/<ps_code>/main-schematic", methods=["POST"])
def api_zuken_kb_main_schematic(ps_code):
    """Wskazuje główny schemat projektu spośród kilku PDF-ów w folderze."""
    lang = _app_lang()
    ps = (ps_code or "").strip().upper()
    if not _valid_ps_code(ps):
        return jsonify({"error": zuken_service.zsmsg("kbBadPs", lang, v=ps_code)}), 400
    data = request.get_json(silent=True) or {}
    try:
        res = zuken_service.set_main_schematic(ps, data.get("path") or "", lang=lang)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return (jsonify(res), 200) if res.get("status") == "success" else (jsonify(res), 400)


@app.route("/api/zuken/kb/<ps_code>/main-e3s", methods=["POST"])
def api_zuken_kb_main_e3s(ps_code):
    """Wskazuje główny plik projektu Zuken (.e3s) spośród kilku w folderze."""
    lang = _app_lang()
    ps = (ps_code or "").strip().upper()
    if not _valid_ps_code(ps):
        return jsonify({"error": zuken_service.zsmsg("kbBadPs", lang, v=ps_code)}), 400
    data = request.get_json(silent=True) or {}
    try:
        res = zuken_service.set_main_e3s(ps, data.get("path") or "", lang=lang)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return (jsonify(res), 200) if res.get("status") == "success" else (jsonify(res), 400)


@app.route("/api/zuken/kb/<ps_code>/open-main", methods=["POST"])
def api_zuken_kb_open_main(ps_code):
    """Otwiera główny plik projektu: kind='e3s' (Zuken E3) lub 'pdf' (aktywny schemat)."""
    if _is_server_mode():
        return jsonify({"error": smsg("srvLocalOnly")}), 400
    lang = _app_lang()
    ps = (ps_code or "").strip().upper()
    if not _valid_ps_code(ps):
        return jsonify({"error": zuken_service.zsmsg("kbBadPs", lang, v=ps_code)}), 400
    kind = ((request.get_json(silent=True) or {}).get("kind") or "e3s").lower()
    try:
        res = zuken_service.open_main_file(ps, "pdf" if kind == "pdf" else "e3s", lang=lang)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return (jsonify(res), 200) if res.get("status") == "success" else (jsonify(res), 400)


@app.route("/api/zuken/kb/<ps_code>/controller", methods=["GET"])
def api_zuken_kb_controller_get(ps_code):
    """Ustawienia sterownika projektu + kandydaci na plik raportu logiki."""
    try:
        return jsonify({
            "ps_code": ps_code,
            "settings": zuken_service.get_controller_settings(ps_code),
            "candidates": zuken_service.kb_controller_candidates(ps_code)
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/kb/<ps_code>/controller", methods=["POST"])
def api_zuken_kb_controller_set(ps_code):
    """Zapisuje ustawienia sterownika projektu (typ i/lub plik raportu)."""
    lang = _app_lang()
    ps = (ps_code or "").strip().upper()
    if not _valid_ps_code(ps):
        return jsonify({"error": zuken_service.zsmsg("kbBadPs", lang, v=ps_code)}), 400
    data = request.get_json(silent=True) or {}
    try:
        kwargs = {}
        if "controller_type" in data:
            kwargs["controller_type"] = data["controller_type"]
        if "controller_file" in data:
            kwargs["controller_file"] = data["controller_file"]
        if not kwargs:
            return jsonify({"error": "empty payload"}), 400
        zuken_service.set_controller_settings(ps, **kwargs)
        return jsonify({"status": "success",
                        "settings": zuken_service.get_controller_settings(ps)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/reworks", methods=["GET"])
def api_zuken_reworks_list():
    """Lista reworków projektu PS (opcjonalnie filtr statusu)."""
    ps = (request.args.get("ps") or "").strip().upper()
    status = (request.args.get("status") or "").strip() or None
    try:
        return jsonify({"reworks": zuken_service.list_reworks(ps, status=status)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/reworks", methods=["POST"])
def api_zuken_reworks_create():
    """Tworzy rework dla projektu PS."""
    lang = _app_lang()
    data = request.get_json(silent=True) or {}
    ps = (data.get("ps_code") or "").strip().upper()
    if not _valid_ps_code(ps):
        return jsonify({"error": zuken_service.zsmsg("kbBadPs", lang, v=ps)}), 400
    if not (data.get("title") or "").strip():
        return jsonify({"error": "title required"}), 400
    try:
        rw = zuken_service.create_rework(
            ps,
            title=data.get("title"),
            description=data.get("description"),
            connector=data.get("connector"),
            pin_changes=data.get("pin_changes"),
            vehicle_range=data.get("vehicle_range"),
            attachment=data.get("attachment"),
            status=data.get("status") or "open",
        )
        return jsonify({"status": "success", "rework": rw})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/reworks/<int:rid>", methods=["PUT"])
def api_zuken_reworks_update(rid):
    """Aktualizuje rework (pola częściowe, np. status)."""
    data = request.get_json(silent=True) or {}
    fields = {k: data[k] for k in
              ("title", "description", "connector", "pin_changes",
               "vehicle_range", "attachment", "status") if k in data}
    try:
        rw = zuken_service.update_rework(rid, **fields)
        if not rw:
            return jsonify({"error": smsg("notFound")}), 404
        return jsonify({"status": "success", "rework": rw})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/reworks/<int:rid>", methods=["DELETE"])
def api_zuken_reworks_delete(rid):
    """Usuwa rework."""
    try:
        zuken_service.delete_rework(rid)
        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/reworks/<int:rid>/photos", methods=["GET"])
def api_zuken_rework_photos_list(rid):
    """Metadane zdjęć reworka (dwie sekcje: side='bad'/'good')."""
    zuken_service.init_zuken_tables()
    conn = get_db_connection()
    try:
        rows = conn.execute(
            "SELECT id, filename, side, created FROM zuken_rework_photos "
            "WHERE rework_id=? ORDER BY created", (rid,)).fetchall()
        return jsonify({"photos": [dict(r) for r in rows]})
    finally:
        conn.close()


@app.route("/api/zuken/reworks/<int:rid>/photos", methods=["POST"])
def api_zuken_rework_photos_add(rid):
    """Dodaje zdjęcie do reworka (side='bad' | 'good')."""
    zuken_service.init_zuken_tables()
    data = request.get_json(silent=True) or {}
    raw_b64 = data.get("data") or ""
    if not raw_b64:
        return jsonify({"error": smsg("artNrPhotoRequired")}), 400
    side = "good" if (data.get("side") == "good") else "bad"
    try:
        raw = base64.b64decode(raw_b64)
        img_data = optimize_image_bytes(raw)
    except Exception:
        return jsonify({"error": smsg("fetchFail")}), 400
    photo_id = str(_uuid.uuid4())
    conn = get_db_connection()
    try:
        conn.execute(
            "INSERT INTO zuken_rework_photos (id, rework_id, side, filename, data, created) "
            "VALUES (?,?,?,?,?,?)",
            (photo_id, rid, side, data.get("filename", "foto.jpg"),
             img_data, _dt.now().isoformat(timespec="seconds")))
        conn.commit()
        checkpoint_wal(conn)
    finally:
        conn.close()
    return jsonify({"id": photo_id, "side": side}), 201


@app.route("/api/zuken/rework-photos/<photo_id>/raw", methods=["GET"])
def api_zuken_rework_photo_raw(photo_id):
    """Strumień obrazu do <img> (miniatury i podgląd)."""
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT filename, data FROM zuken_rework_photos WHERE id=?",
            (photo_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return jsonify({"error": smsg("photoNotFound")}), 404
    return Response(row["data"], mimetype="image/jpeg",
                    headers={"Cache-Control": "public, max-age=3600"})


@app.route("/api/zuken/rework-photos/<photo_id>", methods=["DELETE"])
def api_zuken_rework_photo_delete(photo_id):
    """Usuwa zdjęcie reworka."""
    conn = get_db_connection()
    try:
        _mark_deleted(conn.cursor(), "zuken_rework_photos", photo_id)
        conn.execute("DELETE FROM zuken_rework_photos WHERE id=?", (photo_id,))
        conn.commit()
        checkpoint_wal(conn)
    finally:
        conn.close()
    return jsonify({"status": "ok"})


@app.route("/api/zuken/kb/<ps_code>/open-folder", methods=["POST"])
def api_zuken_kb_open_folder(ps_code):
    """Tworzy (jeśli trzeba) i otwiera folder Bazy wiedzy danego PS w Eksploratorze Windows."""
    if _is_server_mode():
        return jsonify({"error": smsg("srvLocalOnly")}), 400
    lang = _app_lang()
    ps = (ps_code or "").strip().upper()
    if not _valid_ps_code(ps):
        return jsonify({"error": zuken_service.zsmsg("kbBadPs", lang, v=ps_code)}), 400
    try:
        kb_dir = zuken_service._kb_dir_for_ps(ps)
        os.makedirs(kb_dir, exist_ok=True)
        if hasattr(os, "startfile"):
            os.startfile(kb_dir)
        else:
            subprocess.Popen(["xdg-open", kb_dir])
        return jsonify({"status": "success", "folder": kb_dir})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/kb/<ps_code>/open-file", methods=["POST"])
def api_zuken_kb_open_file(ps_code):
    """Otwiera wskazany plik z drzewa Bazy wiedzy projektu w domyślnej aplikacji."""
    if _is_server_mode():
        return jsonify({"error": smsg("srvLocalOnly")}), 400
    lang = _app_lang()
    ps = (ps_code or "").strip().upper()
    if not _valid_ps_code(ps):
        return jsonify({"error": zuken_service.zsmsg("kbBadPs", lang, v=ps_code)}), 400
    data = request.get_json() or {}
    rel = (data.get("path") or "").strip().replace("/", os.sep).replace("\\", os.sep)
    base = os.path.normpath(zuken_service._kb_dir_for_ps(ps))
    full = os.path.normpath(os.path.join(base, rel))
    if not rel or rel.startswith("..") or not full.startswith(base + os.sep) or not os.path.isfile(full):
        return jsonify({"error": smsg("notFound")}), 404
    try:
        if hasattr(os, "startfile"):
            os.startfile(full)
        else:
            subprocess.Popen(["xdg-open", full])
        return jsonify({"status": "success", "file": rel})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _serve_kb_file(full_path):
    """Serwuje plik z Bazy wiedzy: inline dla typów renderowanych w przeglądarce,
    jako załącznik dla reszty (.e3s, .xlsx, .msg…)."""
    fname = os.path.basename(full_path)
    ext = os.path.splitext(fname)[1].lower()
    mime_map = {
        ".pdf": "application/pdf",
        ".txt": "text/plain; charset=utf-8",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".html": "text/html; charset=utf-8",
        ".htm": "text/html; charset=utf-8",
    }
    mimetype = mime_map.get(ext, "application/octet-stream")
    as_attachment = ext not in mime_map
    response = send_from_directory(os.path.dirname(full_path), fname,
                                   mimetype=mimetype, as_attachment=as_attachment)
    if not as_attachment:
        response.headers["Content-Disposition"] = f'inline; filename="{fname}"'
    return response


@app.route("/api/zuken/kb/<ps_code>/file")
def api_zuken_kb_get_file(ps_code):
    """Serwuje dowolny plik z drzewa Bazy wiedzy projektu (podgląd inline / pobranie).
    Klienci serwerowi używają tego zamiast otwierania w systemie."""
    lang = _app_lang()
    ps = (ps_code or "").strip().upper()
    if not _valid_ps_code(ps):
        return jsonify({"error": zuken_service.zsmsg("kbBadPs", lang, v=ps_code)}), 400
    rel = (request.args.get("path") or "").strip().replace("/", os.sep).replace("\\", os.sep)
    base = os.path.normpath(zuken_service._kb_dir_for_ps(ps))
    full = os.path.normpath(os.path.join(base, rel))
    if not rel or rel.startswith("..") or not full.startswith(base + os.sep) or not os.path.isfile(full):
        return jsonify({"error": smsg("notFound")}), 404
    return _serve_kb_file(full)


@app.route("/api/zuken/e3s/<int:schematic_id>")
def api_zuken_e3s_file(schematic_id):
    """Serwuje plik .e3s odpowiadający schematowi. Klient serwerowy (exe) pobiera
    go do lokalnego cache i otwiera w Zuken E3.view na własnym komputerze."""
    conn = zuken_service.get_db()
    try:
        row = conn.execute(
            "SELECT filepath FROM zuken_pdf_schematics WHERE id=?",
            (schematic_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return jsonify({"error": smsg("schematicNotFound2")}), 404
    filepath = zuken_service.resolve_kb_filepath(row["filepath"], heal_db=True)
    e3s = zuken_service.find_e3s_counterpart(filepath) if filepath else None
    if not e3s or not os.path.exists(e3s):
        return jsonify({"error": smsg("noE3sFile")}), 404
    return send_from_directory(os.path.dirname(e3s), os.path.basename(e3s),
                              as_attachment=True)


@app.route("/api/zuken/kb/<ps_code>/process", methods=["POST"])
def api_zuken_kb_process(ps_code):
    """Przetwarza pliki Bazy wiedzy danego PS: import XLSX, indeksacja PDF i generowanie zestawień."""
    lang = _app_lang()
    ps = (ps_code or "").strip().upper()
    if not _valid_ps_code(ps):
        return jsonify({"error": zuken_service.zsmsg("kbBadPs", lang, v=ps_code)}), 400
    try:
        res = zuken_service.process_ps_knowledge_base(ps, lang=lang)
        _audit_autoscan(ps)
        return jsonify(res)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/pdf/schematics", methods=["GET"])
def api_zuken_pdf_schematics():
    """Zwraca listę zarejestrowanych schematów PDF z informacją o wersjach."""
    try:
        schematics = zuken_service.get_pdf_schematics()
        return jsonify({"schematics": schematics})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/pdf/view/<int:schematic_id>")
def api_zuken_pdf_view(schematic_id):
    """Serwuje plik PDF ze schematem do podglądu inline w przeglądarce."""
    try:
        conn = zuken_service.get_db()
        cur = conn.cursor()
        cur.execute("SELECT filepath, filename FROM zuken_pdf_schematics WHERE id = ?", (schematic_id,))
        row = cur.fetchone()
        conn.close()
        if not row:
            return jsonify({"error": smsg("schematicNotFound")}), 404
        
        filepath = zuken_service.resolve_kb_filepath(row["filepath"], heal_db=True)
        if not os.path.exists(filepath):
            return jsonify({"error": smsg("physFileMissing", v=filepath)}), 404

        dir_path = os.path.dirname(filepath)
        file_name = os.path.basename(filepath)
        ext = os.path.splitext(file_name)[1].lower()
        mime_map = {
            ".pdf": "application/pdf",
            ".txt": "text/plain; charset=utf-8",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".html": "text/html; charset=utf-8",
            ".htm": "text/html; charset=utf-8",
        }
        mimetype = mime_map.get(ext, "application/octet-stream")
        as_attachment = ext not in mime_map
        response = send_from_directory(dir_path, file_name, mimetype=mimetype, as_attachment=as_attachment)
        if not as_attachment:
            response.headers["Content-Disposition"] = f'inline; filename="{file_name}"'
        return response
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/pdf/open", methods=["POST"])
def api_zuken_pdf_open():
    """Otwiera wskazany schemat w Zuken E3.series (jeśli zainstalowany) lub w SumatraPDF / Acrobat na właściwym arkuszu."""
    if _is_server_mode():
        return jsonify({"error": smsg("srvLocalOnly")}), 400
    try:
        data = request.get_json() or {}
        schematic_id = data.get("schematic_id")
        page = int(data.get("page", 1))

        conn = zuken_service.get_db()
        cur = conn.cursor()
        cur.execute("SELECT filepath, filename FROM zuken_pdf_schematics WHERE id = ?", (schematic_id,))
        row = cur.fetchone()

        sheet_number = None
        sheet_title = None
        if row:
            cur.execute(
                "SELECT sheet_number, sheet_title FROM zuken_pdf_sheets WHERE schematic_id = ? AND page_number = ?",
                (schematic_id, page)
            )
            sheet_row = cur.fetchone()
            if sheet_row:
                sheet_number = sheet_row["sheet_number"]
                sheet_title = sheet_row["sheet_title"]

        conn.close()

        if not row:
            return jsonify({"error": smsg("schematicNotFound2")}), 404

        filepath = zuken_service.resolve_kb_filepath(row["filepath"], heal_db=True)
        target = (data.get("target") or "").lower()

        # Dokumenty projektu inne niż PDF (txt, msg, xlsx…) otwieramy w domyślnej aplikacji
        if os.path.splitext(filepath)[1].lower() != ".pdf":
            try:
                if hasattr(os, "startfile"):
                    os.startfile(filepath)
                else:
                    subprocess.Popen(["xdg-open", filepath])
                return jsonify({"status": "success", "message": zuken_service.zsmsg("openedDefault", _app_lang())})
            except Exception as e:
                return jsonify({"error": str(e)}), 500

        if target == "pdf":
            ok, msg = zuken_service.open_pdf_in_system(filepath, page_number=page, lang=_app_lang())
        elif target == "zuken":
            e3s_file = zuken_service.find_e3s_counterpart(filepath)
            if e3s_file and os.path.exists(e3s_file):
                ok, msg = zuken_service.open_in_zuken(e3s_file, sheet_number=sheet_number, sheet_title=sheet_title, lang=_app_lang())
            else:
                ok, msg = False, smsg("noE3sFile")
        else:
            ok, msg = zuken_service.open_schematic_in_system(
                filepath,
                page_number=page,
                sheet_number=sheet_number,
                sheet_title=sheet_title,
                lang=_app_lang()
            )

        if ok:
            return jsonify({"status": "success", "message": msg})
        else:
            return jsonify({"status": "error", "message": msg}), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/glossary", methods=["GET", "POST"])
def api_zuken_glossary():
    """Pobiera lub dodaje/aktualizuje wpis w słowniku skrótów Zuken."""
    if request.method == "GET":
        try:
            conn = zuken_service.get_db()
            cur = conn.cursor()
            cur.execute("SELECT prefix, category, desc_pl, desc_en FROM zuken_glossary ORDER BY category, prefix;")
            rows = [dict(r) for r in cur.fetchall()]
            conn.close()
            return jsonify({"glossary": rows})
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    else:
        data = request.get_json() or {}
        prefix = (data.get("prefix") or "").strip().upper()
        category = (data.get("category") or "Ogólne").strip()
        desc_pl = (data.get("desc_pl") or "").strip()
        desc_en = (data.get("desc_en") or "").strip()

        if not prefix or not desc_pl:
            return jsonify({"error": smsg("prefixDescRequired")}), 400

        try:
            conn = zuken_service.get_db()
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO zuken_glossary (prefix, category, desc_pl, desc_en)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(prefix) DO UPDATE SET
                    category=excluded.category,
                    desc_pl=excluded.desc_pl,
                    desc_en=excluded.desc_en;
            """, (prefix, category, desc_pl, desc_en))
            conn.commit()
            conn.close()
            return jsonify({"ok": True, "message": smsg("prefixSaved", v=prefix)})
        except Exception as e:
            return jsonify({"error": str(e)}), 500


@app.route("/api/ai/diagnose", methods=["POST"])
def api_ai_diagnose():
    """Główny endpoint podpowiedzi diagnostycznej (100% lokalny offline)."""
    data = request.get_json() or {}
    element = data.get("element", "")
    typ = data.get("typ", "")
    opis = data.get("opisProblem", "") or data.get("opis", "")
    ps_code = data.get("projekt", "") or data.get("ps_code", "")
    client = data.get("klient", "") or data.get("client", "")
    vin = data.get("vin", "")
    record_id = data.get("record_id") or data.get("recordId", "")
    solution_id = data.get("solution_id") or data.get("solutionId", "")

    try:
        result = zuken_service.diagnose_defect(
            element=element,
            typ=typ,
            opisProblem=opis,
            ps_code=ps_code,
            client=client,
            vin=vin,
            record_id=record_id,
            solution_id=solution_id,
            lang=_app_lang()
        )
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ═══════════════════════════════════════════════════════════════════
# ENDPOINTY API DLA BOM (BILL OF MATERIAL) I ZDJĘĆ KOMPONENTÓW
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/zuken/bom/catalog", methods=["GET"])
def api_zuken_bom_catalog():
    """Zwraca katalog artykułów z BOM z filtrowaniem i paginacją."""
    try:
        query = request.args.get("q", "") or request.args.get("query", "")
        supplier = request.args.get("supplier", "")
        category = request.args.get("category", "")
        ps_code = request.args.get("ps_code", "") or request.args.get("projekt", "")
        has_image = request.args.get("has_image", "")
        limit = int(request.args.get("limit", 100))
        offset = int(request.args.get("offset", 0))

        data = zuken_service.get_bom_catalog(
            query=query,
            supplier=supplier,
            category=category,
            ps_code=ps_code,
            has_image=has_image,
            limit=limit,
            offset=offset,
            lang=_app_lang()
        )
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/bom/suppliers", methods=["GET"])
def api_zuken_bom_suppliers():
    """Zwraca listę dostawców z BOM."""
    try:
        suppliers = zuken_service.get_bom_suppliers()
        return jsonify({"suppliers": suppliers})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/bom/categories", methods=["GET"])
def api_zuken_bom_categories():
    """Zwraca listę kategorii komponentów z BOM."""
    try:
        categories = zuken_service.get_bom_categories()
        return jsonify({"categories": categories})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/bom/image/<path:filename>")
def api_zuken_bom_image(filename):
    """Serwuje lokalne zdjęcie złączki lub komponentu z folderu Baza wiedzy/zdjecia_komponentow/."""
    try:
        clean_name = os.path.basename(filename)
        # najnowsza wersja pliku: lokalna KB albo katalog spakowany z update'u
        img_path = zuken_service.resolve_bom_image_path(clean_name)
        if not img_path:
            return jsonify({"error": smsg("photoNotFound")}), 404

        response = send_from_directory(os.path.dirname(img_path), clean_name)
        response.headers["Cache-Control"] = "no-cache"
        return response
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/bom/upload-image", methods=["POST"])
def api_zuken_bom_upload_image():
    """
    Zapisuje zdjęcie złączki w folderze lokalnym Bazy Wiedzy.
    Obsługuje zarówno wklejanie ze schowka (Base64) jak i wysyłanie pliku (Multipart).
    """
    try:
        article_number = ""
        img_bytes = None
        ext = "jpg"

        if request.is_json:
            data = request.get_json() or {}
            article_number = (data.get("article_number") or "").strip()
            image_data = data.get("image_data") or ""
            if "base64," in image_data:
                header, b64_str = image_data.split("base64,", 1)
                img_bytes = base64.b64decode(b64_str)
                if "png" in header:
                    ext = "png"
                elif "webp" in header:
                    ext = "webp"
            elif image_data:
                img_bytes = base64.b64decode(image_data)
        elif "file" in request.files:
            f = request.files["file"]
            article_number = request.form.get("article_number", "").strip()
            if f and f.filename:
                _, f_ext = os.path.splitext(f.filename)
                ext = f_ext.lstrip(".") or "jpg"
                img_bytes = f.read()

        if not article_number or not img_bytes:
            return jsonify({"error": smsg("artNrPhotoRequired")}), 400

        ok, res = zuken_service.save_component_image(article_number, img_bytes, ext=ext, lang=_app_lang())
        if ok:
            return jsonify({"status": "success", "image_url": res, "message": smsg("photoSavedKb")})
        else:
            return jsonify({"error": res}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/bom/images/search", methods=["GET"])
def api_zuken_bom_images_search():
    """Wyszukuje w sieci propozycje zdjęć dla wskazanego artykułu."""
    try:
        article = (request.args.get("article") or "").strip()
        supplier = (request.args.get("supplier") or "").strip()
        category = (request.args.get("category") or "").strip()
        desc = (request.args.get("desc") or "").strip()
        query = (request.args.get("query") or request.args.get("q") or "").strip()

        if not article and not query:
            return jsonify({"error": smsg("articleOrQuery")}), 400

        candidates = zuken_service.search_component_image_candidates(
            article_number=article,
            supplier=supplier,
            category=category,
            desc=desc,
            max_results=8,
            custom_query=query
        )
        return jsonify({
            "status": "success",
            "article_number": article,
            "query": query,
            "candidates": candidates
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/bom/images/fetch-one", methods=["POST"])
def api_zuken_bom_images_fetch_one():
    """
    Pobiera wybrane zdjęcie z URL lub automatycznie najlepsze z sieci
    i zapisuje je w Bazie wiedzy dla danego artykułu.
    """
    try:
        data = request.get_json() or {}
        article = (data.get("article_number") or "").strip()
        image_url = (data.get("image_url") or "").strip()
        supplier = (data.get("supplier") or "").strip()
        category = (data.get("category") or "").strip()
        desc = (data.get("description") or "").strip()
        custom_query = (data.get("query") or "").strip()

        if not article:
            return jsonify({"error": smsg("artNrRequired")}), 400

        if image_url:
            ok, res, fname = zuken_service.download_and_optimize_component_image(article, image_url, lang=_app_lang())
            if ok:
                return jsonify({"status": "success", "image_url": res, "filename": fname, "message": smsg("photoFetched")})
            return jsonify({"error": res}), 400
        else:
            ok, res, msg = zuken_service.auto_fetch_single_component_image(article, supplier, category, desc, custom_query=custom_query, lang=_app_lang())
            if ok:
                return jsonify({"status": "success", "image_url": res, "message": msg})
            return jsonify({"error": msg or smsg("fetchFail")}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/bom/images/delete", methods=["POST", "DELETE"])
def api_zuken_bom_images_delete():
    """Usuwa przypisane zdjęcie komponentu z Bazy wiedzy."""
    try:
        data = request.get_json() or {}
        article = (data.get("article_number") or request.args.get("article") or "").strip()
        if not article:
            return jsonify({"error": smsg("artNrRequired")}), 400

        ok, msg = zuken_service.delete_component_image(article, lang=_app_lang())
        if ok:
            return jsonify({"status": "success", "message": msg})
        return jsonify({"error": msg}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/bom/images/batch-count", methods=["GET"])
def api_zuken_bom_images_batch_count():
    """Zwraca dokładną zdeduplikowaną liczbę komponentów do pobrania dla danego zakresu."""
    try:
        scope = request.args.get("scope", "all")
        ps_code = request.args.get("ps_code", "")
        only_missing = request.args.get("only_missing", "true").lower() in ["true", "1", "yes"]
        items = zuken_service.get_batch_target_items(scope=scope, ps_code=ps_code if ps_code else None, only_missing=only_missing)
        return jsonify({
            "status": "success",
            "scope": scope,
            "count": len(items)
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/bom/images/batch-start", methods=["POST"])
def api_zuken_bom_images_batch_start():
    """Uruchamia masowe pobieranie brakujących zdjęć komponentów w tle."""
    try:
        data = request.get_json() or {}
        ps_code = data.get("ps_code") or None
        category = data.get("category") or None
        scope = data.get("scope") or "all"
        only_missing = bool(data.get("only_missing", True))
        delay_sec = float(data.get("delay_sec", 1.0))

        ok, msg = zuken_service.start_batch_image_download(
            ps_code=ps_code,
            category=category,
            scope=scope,
            only_missing=only_missing,
            delay_sec=delay_sec,
            lang=_app_lang()
        )
        if ok:
            return jsonify({"status": "success", "message": msg})
        return jsonify({"error": msg}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/bom/images/batch-status", methods=["GET"])
def api_zuken_bom_images_batch_status():
    """Zwraca bieżący stan masowego pobierania zdjęć."""
    try:
        st = zuken_service.get_batch_image_download_status()
        return jsonify(st)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/bom/images/batch-stop", methods=["POST"])
def api_zuken_bom_images_batch_stop():
    """Zatrzymuje masowe pobieranie zdjęć."""
    try:
        ok, _msg = zuken_service.stop_batch_image_download()
        return jsonify({"status": "success" if ok else "error",
                        "message": smsg("batchStopSignal" if ok else "noBatchRunning")})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ═══════════════════════════════════════════════════════════════════
# ENDPOINTY DLA ZESTAWIEŃ TECHNICZNYCH ZUKEN E3 (PS)
# ═══════════════════════════════════════════════════════════════════


@app.route("/api/zuken/ps-projects", methods=["GET"])
def api_zuken_ps_projects():
    """Zwraca listę projektów PS z Bazy wiedzy oraz stan ich zestawień."""
    try:
        projs = zuken_service.get_available_ps_projects(lang=_app_lang())
        return jsonify({"projects": projs})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/summaries/generate", methods=["POST"])
def api_zuken_summaries_generate():
    """Generuje zestawienia (złącza z pinoutem, bezpieczniki, przekaźniki) dla wybranego PS."""
    try:
        data = request.get_json() or {}
        ps_code = data.get("ps_code") or request.form.get("ps_code") or ""
        if not ps_code:
            return jsonify({"error": smsg("psRequired")}), 400

        res = zuken_service.generate_ps_technical_summaries(ps_code, lang=_app_lang())
        if res.get("status") == "error":
            return jsonify(res), 400
        _audit_autoscan(ps_code)
        return jsonify(res)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/summaries/connectors", methods=["GET"])
def api_zuken_summaries_connectors():
    """Zwraca listę złączy wraz z kompletnym pinoutem dla projektu PS."""
    try:
        ps_code = request.args.get("ps", "") or request.args.get("ps_code", "")
        search = request.args.get("q", "") or request.args.get("search", "")
        system_filter = request.args.get("system", "")
        limit = int(request.args.get("limit", 100))
        offset = int(request.args.get("offset", 0))

        if not ps_code:
            return jsonify({"error": smsg("psParamRequired")}), 400

        data = zuken_service.get_ps_connectors(
            ps_code=ps_code,
            search=search,
            system_filter=system_filter,
            limit=limit,
            offset=offset,
            lang=_app_lang()
        )
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/summaries/connector-types", methods=["GET"])
def api_zuken_summaries_connector_types():
    """Lista złączy PS z artykułami — raport typów bez rysunku."""
    try:
        ps_code = request.args.get("ps", "")
        if not ps_code:
            return jsonify({"error": smsg("psParamRequired")}), 400
        return jsonify(zuken_service.get_ps_connector_types(ps_code))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/conn-pinouts", methods=["GET", "POST", "DELETE"])
def api_zuken_conn_pinouts():
    """Pinouty złączy zdefiniowane ręcznie przez użytkownika (per nr artykułu)."""
    try:
        if request.method == "GET":
            return jsonify({"items": zuken_service.get_conn_pinouts()})
        if request.method == "DELETE":
            art = (request.args.get("article") or "").strip()
            if not art:
                return jsonify({"error": "article required"}), 400
            zuken_service.delete_conn_pinout(art)
            return jsonify({"status": "success"})
        data = request.get_json(silent=True) or {}
        art = (data.get("article") or "").strip()
        rows = int(data.get("rows") or 0)
        cols = int(data.get("cols") or 0)
        pmap = data.get("map")
        if not art or rows < 1 or cols < 1 or not isinstance(pmap, list):
            return jsonify({"error": "article/rows/cols/map required"}), 400
        zuken_service.save_conn_pinout(
            art, rows, cols, pmap,
            gender=data.get("gender") or "F",
            note=data.get("note") or "",
            devices=data.get("devices"),
            unverified=data.get("unverified"),
            latch_side=data.get("latchSide"))
        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/summaries/fuses", methods=["GET"])
def api_zuken_summaries_fuses():
    """Zwraca zestaw bezpieczników dla projektu PS."""
    try:
        ps_code = request.args.get("ps", "") or request.args.get("ps_code", "")
        search = request.args.get("q", "") or request.args.get("search", "")
        limit = int(request.args.get("limit", 100))
        offset = int(request.args.get("offset", 0))

        if not ps_code:
            return jsonify({"error": smsg("psParamRequired")}), 400

        data = zuken_service.get_ps_fuses(
            ps_code=ps_code,
            search=search,
            limit=limit,
            offset=offset,
            lang=_app_lang()
        )
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/summaries/relays", methods=["GET"])
def api_zuken_summaries_relays():
    """Zwraca zestaw przekaźników dla projektu PS."""
    try:
        ps_code = request.args.get("ps", "") or request.args.get("ps_code", "")
        search = request.args.get("q", "") or request.args.get("search", "")
        limit = int(request.args.get("limit", 100))
        offset = int(request.args.get("offset", 0))

        if not ps_code:
            return jsonify({"error": smsg("psParamRequired")}), 400

        data = zuken_service.get_ps_relays(
            ps_code=ps_code,
            search=search,
            limit=limit,
            offset=offset,
            lang=_app_lang()
        )
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/signal-path", methods=["GET"])
def api_zuken_signal_path():
    """Śledzenie sygnału przez graf połączeń — 'skąd dokąd jakim przewodem'.
    q przyjmuje formy: X429, X429:3, 'X429 pin 3', FH12, RT94..."""
    try:
        ps_code = request.args.get("ps", "") or request.args.get("ps_code", "")
        query = request.args.get("q", "") or request.args.get("query", "")
        if not ps_code or not query:
            return jsonify({"error": smsg("psQRequired")}), 400
        return jsonify(zuken_service.trace_signal_net(ps_code, query, lang=_app_lang()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/circuit-path", methods=["GET"])
def api_zuken_circuit_path():
    """Pełny obwód dla zapytania: tor zasilania (+), tor masy, rozgałęzienia.
    q: urządzenie ('X63', 'X63:1'), nazwa sygnału/odbiornika
    ('12V SOCKET 3', 'gniazdo 12v 3') lub wyjście EVPSS ('O2.12')."""
    try:
        ps_code = request.args.get("ps", "") or request.args.get("ps_code", "")
        query = request.args.get("q", "") or request.args.get("query", "")
        if not query:
            return jsonify({"error": smsg("psQRequired")}), 400
        res = zuken_service.trace_circuit(ps_code, query, lang=_app_lang())
        _audit_annotate_circuit(res, ps_code or res.get("ps_code") or "", query)
        return jsonify(res)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _audit_annotate_circuit(res, ps, query):
    """Znane błędy schematu (otwarte zgłoszenia) i notka terminologii
    pojazdu bazowego dla wyniku asystenta."""
    if not isinstance(res, dict) or not ps:
        return
    try:
        devs, texts, patched = set(), [query], False
        for ld in res.get("loads") or []:
            devs.add(ld.get("device") or "")
            texts += [ld.get("function") or "", ld.get("desc") or ""]
            for p in ld.get("pins") or []:
                for e in p.get("ends") or []:
                    devs.add(e.get("device") or "")
                    for h in e.get("path") or []:
                        patched = patched or bool(h.get("patched"))
        lang = _app_lang()
        res["audit_issues"] = schema_audit.open_issues_for_devices(ps, [d for d in devs if d], lang)
        res["audit_patched"] = patched
        pn = schema_audit.platform_note(ps, texts, lang)
        if pn:
            res["platform_note"] = pn
    except Exception as e:
        print(f"[AUDIT] annotate: {e}")


@app.route("/api/zuken/assist-list", methods=["GET"])
def api_zuken_assist_list():
    """Klikalna lista elementów dla zapytań kategorii asystenta
    ('bezpiecznik 7,5A', '7,5A', 'przekaźnik'). ok=False gdy to nie kategoria."""
    try:
        ps_code = request.args.get("ps", "") or request.args.get("ps_code", "")
        query = request.args.get("q", "") or request.args.get("query", "")
        return jsonify(zuken_service.assistant_list(ps_code, query, lang=_app_lang()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/aliases", methods=["GET", "POST", "DELETE"])
def api_zuken_aliases():
    """Nazwy firmowe/robocze dla asystenta ('gniazdo NAK' -> EJECT/SHORELINE).
    GET: wbudowane + użytkownika; POST {phrase, terms}: dodaj/nadpisz;
    DELETE {phrase}: usuń własny."""
    try:
        if request.method == "GET":
            return jsonify(zuken_service.list_query_aliases())
        data = request.get_json() or {}
        phrase = (data.get("phrase") or "").strip()
        if not phrase:
            return jsonify({"error": smsg("psQRequired")}), 400
        if request.method == "DELETE":
            return jsonify(zuken_service.delete_query_alias(phrase))
        terms = (data.get("terms") or "").strip()
        if not terms:
            return jsonify({"error": smsg("psQRequired")}), 400
        return jsonify(zuken_service.upsert_query_alias(phrase, terms))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/terms", methods=["GET", "POST", "DELETE"])
def api_zuken_terms():
    """Słownik tłumaczeń tekstów schematu (zuken_translations).
    GET: lista/kolejka (publiczny); POST/DELETE: edycja — tylko admin."""
    try:
        if request.method == "GET":
            return jsonify(zuken_service.list_terms(
                q=request.args.get("q", "") or "",
                missing=request.args.get("missing", "") in ("1", "true"),
                limit=int(request.args.get("limit", 100)),
                offset=int(request.args.get("offset", 0))))
        user = get_current_user()
        if not user or user.get("role") != "admin":
            return jsonify({"error": smsg("adminRequired")}), 403
        if request.method == "DELETE":
            form = (request.args.get("form") or "").strip()
            if not form:
                return jsonify({"error": "form required"}), 400
            return jsonify(zuken_service.delete_term(form))
        data = request.get_json(silent=True) or {}
        res = zuken_service.upsert_term(data)
        if not res.get("ok"):
            return jsonify(res), 400
        return jsonify(res)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/terms/unknown", methods=["GET"])
def api_zuken_terms_unknown():
    """Kolejka nietłumaczonych terminów schematu (auto-zbierana)."""
    try:
        return jsonify(zuken_service.list_unknown_terms())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/known-devices", methods=["GET"])
def api_zuken_known_devices():
    """Kody aparatów projektu PS — do linkowania kodów w odpowiedziach asystenta."""
    try:
        ps_code = request.args.get("ps", "") or request.args.get("ps_code", "")
        if not ps_code:
            return jsonify({"codes": []})
        return jsonify({"codes": zuken_service.get_ps_device_codes(ps_code)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/summaries/export", methods=["GET"])
def api_zuken_summaries_export():
    """Eksportuje zestawienie do pliku CSV z kodowaniem UTF-8 BOM dla Excela."""
    try:
        ps_code = request.args.get("ps", "") or request.args.get("ps_code", "")
        summary_type = request.args.get("type", "connectors").lower()
        if not ps_code:
            return jsonify({"error": smsg("psParamRequired")}), 400

        if summary_type not in ["connectors", "fuses", "relays"]:
            summary_type = "connectors"

        csv_content = zuken_service.export_ps_summary_csv(ps_code, summary_type=summary_type, lang=_app_lang())
        type_names = {
            "connectors": "zlacza_pinout",
            "fuses": "bezpieczniki",
            "relays": "przekazniki"
        }
        filename = f"{ps_code}_{type_names.get(summary_type, 'zestawienie')}.csv"

        response = Response(csv_content, mimetype="text/csv", content_type="text/csv; charset=utf-8")
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ═══════════════════════════════════════════════════════════════════
# KONTROLA SCHEMATÓW (schema_audit.py) — rejestr błędów projektów Zuken,
# łatki-nakładki dla asystenta, eksport listy dla inżyniera
# ═══════════════════════════════════════════════════════════════════

def _audit_admin():
    """Zalogowany admin albo None (endpointy modyfikujące)."""
    u = get_current_user()
    return u if (u and u.get("role") == "admin") else None


def _is_dev(u):
    """Deweloper = admin z flagą is_dev (nadawaną przez DEV_USERS w config
    albo istniejącego dewelopera; admin nie może nadać sobie deva)."""
    return bool(u and u.get("role") == "admin" and u.get("is_dev"))


def _audit_user_name(u):
    return (u or {}).get("full_name") or (u or {}).get("username") or ""


def _audit_autoscan(ps_code):
    """Po przetworzeniu danych PS: skan etapu 'data' w tle (bez blokowania)."""
    try:
        ps = (ps_code or "").strip().upper()
        if _valid_ps_code(ps):
            schema_audit.start_scan(ps, ("data",))
    except Exception as e:
        print(f"[AUDIT] autoscan: {e}")


def _audit_forbidden():
    return jsonify({"error": smsg("adminRequired")}), 403


@app.route("/api/zuken/audit/issues", methods=["GET"])
def api_audit_issues():
    ps = (request.args.get("ps") or "").strip().upper()
    if not ps:
        return jsonify({"error": smsg("psParamRequired")}), 400
    try:
        return jsonify(schema_audit.list_issues(
            ps, target=request.args.get("target") or None,
            status=request.args.get("status") or None,
            category=request.args.get("category") or None,
            q=request.args.get("q") or "", lang=_app_lang()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/audit/issues", methods=["POST"])
def api_audit_issue_create():
    u = get_current_user()
    if not u:
        return jsonify({"error": smsg("adminRequired")}), 401
    data = request.get_json(silent=True) or {}
    ps = (data.get("ps_code") or "").strip().upper()
    if not _valid_ps_code(ps):
        return jsonify({"error": zuken_service.zsmsg("kbBadPs", _app_lang(), v=ps)}), 400
    if not (data.get("title") or "").strip():
        return jsonify({"error": "title required"}), 400
    try:
        return jsonify({"status": "success", "issue": schema_audit.create_manual_issue(data, user=_audit_user_name(u))})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/audit/observe", methods=["POST"])
def api_audit_observe():
    """Auto-zgłoszenia z frontendu (D14a: artykuł bez rysunku złącza).
    Idempotentne po fingerprincie — każdy zalogowany może wołać."""
    u = get_current_user()
    if not u:
        return jsonify({"error": smsg("adminRequired")}), 401
    data = request.get_json(silent=True) or {}
    kind = (data.get("kind") or "pinout_missing").strip()
    if kind != "pinout_missing":
        return jsonify({"error": "bad kind"}), 400
    try:
        return jsonify(schema_audit.report_pinout_missing(
            data.get("article") or "", desc=data.get("desc") or "",
            ps=data.get("ps") or "", user=_audit_user_name(u)))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/audit/issues/<int:iid>", methods=["GET"])
def api_audit_issue_get(iid):
    it = schema_audit.get_issue(iid, _app_lang())
    if not it:
        return jsonify({"error": schema_audit.amsg("notFound", _app_lang())}), 404
    it["files"] = schema_audit.list_files(iid)
    return jsonify({"issue": it})


@app.route("/api/zuken/audit/issues/<int:iid>", methods=["PUT"])
def api_audit_issue_update(iid):
    if not _audit_admin():
        return _audit_forbidden()
    data = request.get_json(silent=True) or {}
    try:
        return jsonify({"status": "success", "issue": schema_audit.update_issue(iid, data)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/audit/issues/<int:iid>", methods=["DELETE"])
def api_audit_issue_delete(iid):
    if not _audit_admin():
        return _audit_forbidden()
    schema_audit.delete_issue(iid)
    return jsonify({"status": "success"})


@app.route("/api/zuken/audit/issues/bulk", methods=["POST"])
def api_audit_issue_bulk():
    if not _audit_admin():
        return _audit_forbidden()
    data = request.get_json(silent=True) or {}
    n = schema_audit.bulk_status(data.get("ids") or [], data.get("status") or "")
    return jsonify({"status": "success", "updated": n})


@app.route("/api/zuken/audit/issues/<int:iid>/apply", methods=["POST"])
def api_audit_issue_apply(iid):
    u = _audit_admin()
    if not u:
        return _audit_forbidden()
    data = request.get_json(silent=True) or {}
    try:
        res = schema_audit.apply_suggestion(iid, user=_audit_user_name(u), override=data.get("payload"))
        if not res.get("ok"):
            res["error"] = schema_audit.amsg(res.get("error") or "noSuggestion", _app_lang())
            return jsonify(res), 400
        return jsonify(res)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/zuken/audit/issues/<int:iid>/snapshot.png", methods=["GET"])
def api_audit_issue_snapshot(iid):
    it = schema_audit.get_issue(iid)
    try:
        png = schema_audit.snapshot_png(it) if it else None
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    if not png:
        return jsonify({"error": "no snapshot"}), 404
    return Response(png, mimetype="image/png")


@app.route("/api/zuken/audit/issues/<int:iid>/files", methods=["GET", "POST"])
def api_audit_issue_files(iid):
    if request.method == "GET":
        return jsonify({"files": schema_audit.list_files(iid)})
    if not get_current_user():
        return jsonify({"error": smsg("adminRequired")}), 401
    data = request.get_json(silent=True) or {}
    try:
        raw = base64.b64decode(data.get("data") or "")
    except Exception:
        return jsonify({"error": "bad data"}), 400
    if not raw or len(raw) > 15 * 1024 * 1024:
        return jsonify({"error": "bad data"}), 400
    fid = schema_audit.add_file(iid, data.get("filename") or "zrzut.png", raw, data.get("mime") or "image/png")
    return jsonify({"status": "success", "id": fid})


@app.route("/api/zuken/audit/files/<fid>", methods=["GET", "DELETE"])
def api_audit_file(fid):
    if request.method == "DELETE":
        if not _audit_admin():
            return _audit_forbidden()
        schema_audit.delete_file(fid)
        return jsonify({"status": "success"})
    f = schema_audit.get_file(fid)
    if not f:
        return jsonify({"error": "not found"}), 404
    return Response(f["data"], mimetype=f["mime"] or "application/octet-stream")


@app.route("/api/zuken/audit/scan", methods=["POST"])
def api_audit_scan():
    u = _audit_admin()
    if not u:
        return _audit_forbidden()
    data = request.get_json(silent=True) or {}
    if data.get("reset") and not _is_dev(u):
        return jsonify({"error": smsg("devRequired")}), 403
    ps = (data.get("ps") or "").strip().upper()
    if not _valid_ps_code(ps):
        return jsonify({"error": zuken_service.zsmsg("kbBadPs", _app_lang(), v=ps)}), 400
    stages = tuple(s for s in (data.get("stages") or ["data", "pdf"]) if s in ("data", "pdf")) or ("data",)
    if not schema_audit.start_scan(ps, stages, reset=bool(data.get("reset"))):
        return jsonify({"status": "running", "error": schema_audit.amsg("scanRunning", _app_lang())}), 409
    return jsonify({"status": "started"})


@app.route("/api/zuken/post_update", methods=["GET"])
def api_post_update_status():
    st = schema_audit.post_update_status()
    try:
        dv = int(_app_state_get("data_version") or 0)
    except (TypeError, ValueError):
        dv = 0
    st["needed"] = dv < DATA_VERSION
    return jsonify(st)


@app.route("/api/zuken/post_update/start", methods=["POST"])
def api_post_update_start():
    if not _audit_admin():
        return _audit_forbidden()
    if not schema_audit.start_post_update_refresh(lang=_app_lang()):
        return jsonify({"status": "running"}), 409
    return jsonify({"status": "started"})


@app.route("/api/zuken/post_update/finish", methods=["POST"])
def api_post_update_finish():
    """Oznacz bieżącą epokę danych jako widzianą (po odświeżeniu albo
    'Pomiń')."""
    _app_state_set("last_version", VERSION)
    _app_state_set("data_version", DATA_VERSION)
    return jsonify({"status": "ok"})


@app.route("/api/zuken/audit/scan/status", methods=["GET"])
def api_audit_scan_status():
    return jsonify(schema_audit.scan_status())


@app.route("/api/zuken/audit/badge", methods=["GET"])
def api_audit_badge():
    ps = (request.args.get("ps") or "").strip().upper()
    try:
        return jsonify({"count": schema_audit.badge_count(ps) if ps else 0})
    except Exception as e:
        return jsonify({"count": 0, "error": str(e)})


@app.route("/api/zuken/audit/ps-meta", methods=["GET", "POST"])
def api_audit_ps_meta():
    ps = (request.args.get("ps") or (request.get_json(silent=True) or {}).get("ps") or "").strip().upper()
    if not _valid_ps_code(ps):
        return jsonify({"error": zuken_service.zsmsg("kbBadPs", _app_lang(), v=ps)}), 400
    if request.method == "GET":
        out = schema_audit.get_ps_meta(ps)
        if request.args.get("detect") in ("1", "true"):
            out["detected"] = schema_audit.detect_base_vehicle(ps)
        return jsonify(out)
    if not _audit_admin():
        return _audit_forbidden()
    return jsonify(schema_audit.set_ps_meta(ps, request.get_json(silent=True) or {}))


@app.route("/api/zuken/audit/platform-terms", methods=["GET", "POST", "DELETE"])
def api_audit_platform_terms():
    if request.method == "GET":
        return jsonify({"items": schema_audit.list_platform_terms(), "platforms": schema_audit.PLATFORMS})
    if not _audit_admin():
        return _audit_forbidden()
    try:
        if request.method == "DELETE":
            return jsonify({"items": schema_audit.delete_platform_term(request.args.get("term") or "")})
        return jsonify({"items": schema_audit.upsert_platform_term(request.get_json(silent=True) or {})})
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/zuken/audit/patches", methods=["GET", "POST"])
def api_audit_patches():
    if request.method == "GET":
        return jsonify({"items": schema_audit.list_patches((request.args.get("ps") or "").strip().upper() or None)})
    u = _audit_admin()
    if not u:
        return _audit_forbidden()
    data = request.get_json(silent=True) or {}
    try:
        pid = schema_audit.save_patch(data.get("ps_code"), data.get("kind") or "connection", data.get("payload") or {},
                                      user=_audit_user_name(u), patch_id=data.get("id"),
                                      issue_id=data.get("issue_id"), note=data.get("note") or "",
                                      status=data.get("status") or "active")
        return jsonify({"status": "success", "id": pid})
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/zuken/audit/patches/<int:pid>", methods=["PUT", "DELETE"])
def api_audit_patch(pid):
    if not _audit_admin():
        return _audit_forbidden()
    if request.method == "DELETE":
        schema_audit.delete_patch(pid)
    else:
        st = (request.get_json(silent=True) or {}).get("status")
        if st not in ("active", "disabled"):
            return jsonify({"error": "bad status"}), 400
        schema_audit.set_patch_status(pid, st)
    return jsonify({"status": "success"})


@app.route("/api/zuken/audit/export", methods=["POST"])
def api_audit_export():
    u = _audit_admin()
    if not u:
        return _audit_forbidden()
    data = request.get_json(silent=True) or {}
    ps = (data.get("ps") or "").strip().upper()
    if not _valid_ps_code(ps):
        return jsonify({"error": zuken_service.zsmsg("kbBadPs", _app_lang(), v=ps)}), 400
    try:
        res = schema_audit.export_batch(ps, data.get("ids") or [], lang=data.get("lang") or _app_lang(),
                                        to=data.get("to"), user=_audit_user_name(u))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    res["opened"] = False
    if data.get("open", True) and not _is_server_mode() and sys.platform == "win32":
        try:
            os.startfile(res["eml"])
            res["opened"] = True
        except Exception as e:
            res["open_error"] = str(e)
    res["download"] = f"/api/zuken/audit/export/{res['batch_id']}/download"
    return jsonify(res)


@app.route("/api/zuken/audit/export/<int:bid>/download", methods=["GET"])
def api_audit_export_download(bid):
    if not _audit_admin():
        return _audit_forbidden()
    kind = request.args.get("kind") or "eml"
    if kind not in ("eml", "xlsx"):
        kind = "eml"
    path = schema_audit.batch_file(bid, kind)
    if not path:
        return jsonify({"error": "not found"}), 404
    return send_from_directory(os.path.dirname(path), os.path.basename(path), as_attachment=True)


@app.route("/api/zuken/audit/export/<int:bid>/open-folder", methods=["POST"])
def api_audit_export_open_folder(bid):
    if not _audit_admin():
        return _audit_forbidden()
    path = schema_audit.batch_file(bid, "eml")
    if not path or _is_server_mode() or sys.platform != "win32":
        return jsonify({"error": "not available"}), 400
    os.startfile(os.path.dirname(path))
    return jsonify({"status": "success"})


@app.route("/api/zuken/audit/meta", methods=["GET"])
def api_audit_meta():
    return jsonify(schema_audit.meta(_app_lang()))


# ═══════════════════════════════════════════════════════════════════
# ADMIN: MASOWE UZUPEŁNIANIE TŁUMACZEŃ (PL/EN/DE)
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/admin/translate-missing", methods=["POST"])
def admin_translate_missing():
    """Uruchamia w tle masowe tłumaczenie pól usterek/wariantów bez pełnego PL/EN/DE."""
    user = get_current_user()
    if not user or user.get("role") != "admin":
        return jsonify({"error": smsg("adminRequired")}), 403
    with _translate_lock:
        if TRANSLATE_STATE["is_running"]:
            return jsonify({"status": "running",
                            "processed": TRANSLATE_STATE["processed"],
                            "total": TRANSLATE_STATE["total"]})
        TRANSLATE_STATE.update(is_running=True, done=False, total=0,
                               processed=0, translated=0, failed=0, error="")
        threading.Thread(target=_translate_missing_worker, daemon=True).start()
    return jsonify({"status": "started"})


@app.route("/api/admin/translate-missing/status", methods=["GET"])
def admin_translate_missing_status():
    """Zwraca postęp masowego tłumaczenia."""
    user = get_current_user()
    if not user or user.get("role") != "admin":
        return jsonify({"error": smsg("adminRequired")}), 403
    with _translate_lock:
        return jsonify(dict(TRANSLATE_STATE))


# ═══════════════════════════════════════════════════════════════════
# KOPIE ZAPASOWE I SYNCHRONIZACJA MIĘDZY KOMPUTERAMI
# ═══════════════════════════════════════════════════════════════════

def _admin_required():
    """Zwraca użytkownika-admina lub None."""
    user = get_current_user()
    if not user or user.get("role") != "admin":
        return None
    return user


def _backup_file_path(name):
    """Bezpieczna ścieżka do pliku w katalogu backupów (ochrona przed ../)."""
    if not name:
        return None
    root = os.path.realpath(backup_service.BACKUP_DIR)
    path = os.path.realpath(os.path.join(root, name))
    if not path.startswith(root + os.sep) or not os.path.isfile(path):
        return None
    return path


@app.route("/api/backup/status", methods=["GET"])
def api_backup_status():
    """Stan kopii zapasowych: folder, ostatnia kopia, licznik, lista plików."""
    try:
        return jsonify({"status": "ok",
                        **backup_service.backup_status(),
                        "items": backup_service.list_backups()})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/backup/snapshot", methods=["POST"])
def api_backup_snapshot():
    """Szybka, spójna kopia pliku .db do katalogu backupów."""
    try:
        path = backup_service.snapshot_into_backup_dir()
        return jsonify({"status": "ok", "path": path,
                        "name": os.path.basename(path),
                        "size": os.path.getsize(path)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/backup/create", methods=["POST"])
def api_backup_create():
    """Pełny backup ZIP: snapshot .db + manifest + opcjonalnie Baza wiedzy."""
    data = request.get_json(silent=True) or {}
    kb_mode = (data.get("kb") or request.args.get("kb") or "none").lower()
    if kb_mode not in ("none", "delta", "all"):
        kb_mode = "none"
    try:
        res = backup_service.create_backup_package(kb_mode=kb_mode, kind="backup")
        res.pop("manifest", None)
        return jsonify({"status": "ok", **res})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/backup/list", methods=["GET"])
def api_backup_list():
    """Lista plików kopii zapasowych."""
    try:
        return jsonify({"items": backup_service.list_backups(),
                        "backup_dir": backup_service.BACKUP_DIR})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/backup/download/<path:name>", methods=["GET"])
def api_backup_download(name):
    """Pobranie pliku kopii przez przeglądarkę (admin — plik zawiera całą bazę)."""
    if not _admin_required():
        return jsonify({"error": smsg("adminRequired")}), 403
    path = _backup_file_path(name)
    if not path:
        return jsonify({"error": smsg("fileNotFound")}), 404
    return send_from_directory(os.path.dirname(path), os.path.basename(path),
                               as_attachment=True)


@app.route("/api/backup/open-folder", methods=["POST"])
def api_backup_open_folder():
    """Otwiera katalog kopii zapasowych w Eksploratorze Windows."""
    if _is_server_mode():
        return jsonify({"error": smsg("srvLocalOnly")}), 400
    try:
        os.makedirs(backup_service.BACKUP_DIR, exist_ok=True)
        if hasattr(os, "startfile"):
            os.startfile(backup_service.BACKUP_DIR)
        else:
            subprocess.Popen(["xdg-open", backup_service.BACKUP_DIR])
        return jsonify({"status": "ok", "folder": backup_service.BACKUP_DIR})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _uploaded_to_temp():
    """Zapisuje przesłany plik do pliku tymczasowego. Zwraca ścieżkę lub None."""
    if not request.files or "file" not in request.files:
        return None
    f = request.files["file"]
    suffix = os.path.splitext(f.filename or "")[1] or ".zip"
    import tempfile
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    tmp.close()
    f.save(tmp.name)
    return tmp.name


@app.route("/api/sync/export", methods=["POST"])
def api_sync_export():
    """Paczka synchronizacyjna dla drugiego komputera (db + delta Bazy Wiedzy)."""
    data = request.get_json(silent=True) or {}
    kb_mode = (data.get("kb") or request.args.get("kb") or "delta").lower()
    if kb_mode not in ("none", "delta", "all"):
        kb_mode = "delta"
    try:
        res = backup_service.create_backup_package(kb_mode=kb_mode, kind="sync")
        res.pop("manifest", None)
        return jsonify({"status": "ok", **res})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/sync/import", methods=["POST"])
def api_sync_import():
    """Scalanie danych z paczki ZIP lub surowego .db z drugiego komputera (admin)."""
    if not _admin_required():
        return jsonify({"error": smsg("adminRequired")}), 403
    tmp_path = _uploaded_to_temp()
    try:
        if tmp_path:
            res = backup_service.import_package(tmp_path)
        else:
            data = request.get_json(silent=True) or {}
            path = _backup_file_path((data.get("name") or "").strip())
            if not path:
                return jsonify({"error": smsg("fileNotFound")}), 404
            res = backup_service.import_package(path)
        if res.get("status") == "error":
            return jsonify(res), 400
        return jsonify(res)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


# ── Synchronizacja przyrostowa (sync_service): serwer = hub, klient = notebook ──

def _sync_conn():
    conn = get_db_connection()
    try:
        sync_service.get_ctl(conn, "instance_id")
    except Exception:
        conn.rollback()
        sync_service.install(conn)
    return conn


@app.route("/api/sync/info", methods=["GET"])
def api_sync_info():
    if not _admin_required():
        return jsonify({"error": smsg("adminRequired")}), 403
    conn = _sync_conn()
    try:
        st = sync_service.status(conn)
        st["version"] = VERSION
        return jsonify(st)
    finally:
        conn.close()


@app.route("/api/sync/changes", methods=["GET"])
def api_sync_changes():
    if not _admin_required():
        return jsonify({"error": smsg("adminRequired")}), 403
    conn = _sync_conn()
    try:
        out = sync_service.export_changes(
            conn, int(request.args.get("since") or 0),
            exclude_origin=(request.args.get("exclude") or None),
            max_bytes=int(request.args.get("max_bytes") or 3_000_000))
        return jsonify(out)
    finally:
        conn.close()


@app.route("/api/sync/fetch", methods=["POST"])
def api_sync_fetch():
    if not _admin_required():
        return jsonify({"error": smsg("adminRequired")}), 403
    data = request.get_json(silent=True) or {}
    table = data.get("table")
    if table not in sync_service.BY_NAME:
        return jsonify({"error": "unknown table"}), 400
    conn = _sync_conn()
    try:
        return jsonify(sync_service.fetch_rows(conn, table, list(data.get("keys") or [])))
    finally:
        conn.close()


@app.route("/api/sync/push", methods=["POST"])
def api_sync_push():
    if not _admin_required():
        return jsonify({"error": smsg("adminRequired")}), 403
    data = request.get_json(silent=True) or {}
    inst = str(data.get("instance") or "")
    if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", inst):
        return jsonify({"error": "bad instance id"}), 400
    conn = _sync_conn()
    try:
        if inst == sync_service.instance_id(conn):
            return jsonify({"error": "instance id collision"}), 409
        rep = sync_service.apply_changes(conn, data.get("changes") or [], ctx=inst)
        need = rep.pop("need", [])
        conn.commit()
        return jsonify({"status": "ok", "report": rep, "need": need})
    except Exception as e:
        conn.rollback()
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()


# ── Autoryzacja do serwera synchronizacji ──
# Hasło z logowania do aplikacji jest trzymane wyłącznie w pamięci procesu
# (nigdy na dysku); token serwera sync jest zapamiętywany w DATA_DIR jak
# ciasteczko (.server_sync_auth.json) — zmiana hasła go nie unieważnia.
_LOGIN_PW_CACHE = {}
_SRV_AUTH_PATH = os.path.join(DATA_DIR, ".server_sync_auth.json")


def _srv_auth_store():
    try:
        with open(_SRV_AUTH_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _srv_auth_save(store):
    try:
        fd, tmp = tempfile.mkstemp(prefix=".srvauth-", dir=DATA_DIR)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(store, f)
        os.replace(tmp, _SRV_AUTH_PATH)
    except Exception:
        pass


def _srv_token_valid(url, token):
    """True = token działa, False = odrzucony (401/403), None = błąd sieci."""
    try:
        req = urllib.request.Request(url + "/api/auth/me",
                                     headers={"Authorization": "Bearer " + token})
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status == 200
    except urllib.error.HTTPError as e:
        return False if e.code in (401, 403) else None
    except Exception:
        return None


def _server_sync_auth(data, user):
    """Rozwiązuje dostęp do serwera synchronizacji dla żądania.

    Kolejność: dane z żądania (modal) -> SYNC w config/secrets -> hasło z
    bieżącego logowania admina (pamięć) -> token zapamiętany na dysku.
    Zwraca dict {url, username, password, token} albo {error, status}.
    """
    cfg = CFG.get("SYNC") or {}
    url = (data.get("url") or cfg.get("URL") or "").strip().rstrip("/")
    if not url:
        return {"error": "sync_not_configured", "status": 400}
    su = (data.get("username") or cfg.get("USER") or "").strip()
    sp = data.get("password") or cfg.get("PASSWORD") or ""
    if not su and user and user.get("role") == "admin":
        su = (user.get("username") or "").strip()
    if su and not sp:
        sp = _LOGIN_PW_CACHE.get(su.lower()) or ""
    if not su:
        return {"error": "serverAuthRequired", "status": 401}
    key = url + "|" + su.lower()
    store = _srv_auth_store()
    tok = (store.get(key) or {}).get("token") or ""
    if tok:
        valid = _srv_token_valid(url, tok)
        if valid:
            return {"url": url, "username": su, "password": sp, "token": tok}
        if valid is False:
            store.pop(key, None)
            _srv_auth_save(store)
    if not sp:
        return {"error": "serverAuthRequired", "status": 401}
    try:
        tok = kb_sync_service.login(url, su, sp)
    except RuntimeError:
        return {"error": "serverAuthInvalid", "status": 401}
    except Exception as e:
        return {"error": str(e), "status": 502}
    store[key] = {"token": tok, "obtained_at": _dt.now().isoformat(timespec="seconds")}
    _srv_auth_save(store)
    return {"url": url, "username": su, "password": sp, "token": tok}


@app.route("/api/sync/run", methods=["POST"])
def api_sync_run():
    """Uruchamia synchronizację z serwerem z konfiguracji (SYNC_SERVER_URL/USER/PASSWORD w secrets.json)."""
    admin = _admin_required()
    if not admin:
        return jsonify({"error": smsg("adminRequired")}), 403
    data = request.get_json(silent=True) or {}
    auth = _server_sync_auth(data, admin)
    if auth.get("error"):
        return jsonify({"error": auth["error"]}), auth["status"]
    url, user, pw, tok = auth["url"], auth["username"], auth["password"], auth["token"]
    conn = _sync_conn()
    try:
        rep = sync_service.sync_once(conn, url, user, pw, token=tok)
        out = {"status": "ok", **rep}
        if not data.get("skip_kb") and _kb_sync_enabled():
            try:
                kb = kb_sync_service.sync_with_server(
                    url, user, pw, zuken_service.BAZA_WIEDZY_DIR, DATA_DIR, process=True, token=tok)
                if (kb.get("pulled_ps") or kb.get("pulled_components")):
                    kb["local_processing"] = _start_kb_processing(
                        kb.get("pulled_ps") or [], kb.get("pulled_components"), lang=_app_lang())
                out["kb"] = kb
                if kb.get("status") != "ok" or kb.get("conflicts"):
                    out["status"] = "partial"
            except Exception as e:
                out["kb"] = {"status": "error", "error": str(e)}
                out["status"] = "partial"
        elif not data.get("skip_kb"):
            out["kb"] = {"status": "disabled", "message": smsg("kbSyncDisabled")}
        return jsonify(out)
    except Exception as e:
        conn.rollback()
        return jsonify({"status": "error", "error": str(e)}), 502
    finally:
        conn.close()


@app.route("/api/backup/restore", methods=["POST"])
def api_backup_restore():
    """Przywraca bazę z paczki ZIP lub pliku .db — z auto-snapshotem przed (admin)."""
    if not _admin_required():
        return jsonify({"error": smsg("adminRequired")}), 403
    tmp_path = _uploaded_to_temp()
    try:
        if tmp_path:
            include_kb = request.form.get("include_kb", "1") != "0"
            res = backup_service.restore_from_package(tmp_path, include_kb=include_kb)
        else:
            data = request.get_json(silent=True) or {}
            path = _backup_file_path((data.get("name") or "").strip())
            if not path:
                return jsonify({"error": smsg("fileNotFound")}), 404
            res = backup_service.restore_from_package(
                path, include_kb=data.get("include_kb", True))
        if res.get("status") == "error":
            return jsonify(res), 400
        return jsonify(res)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


if __name__ == "__main__":

    init_db()
    port = CFG.get("PORT", 5000)
    host = CFG.get("HOST", "127.0.0.1")
    app.run(host=host, port=port, debug=True)