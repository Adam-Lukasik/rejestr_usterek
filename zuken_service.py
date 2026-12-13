"""
zuken_service.py - Moduł integracji danych Zuken E3.series oraz asystenta diagnostycznego.
Działa w 100% lokalnie (offline) na bazie SQLite i plikach XLSX z katalogu Baza wiedzy.
Obsługuje wiele projektów PS (np. EoE, LAS) oraz wersjonowanie/rewizje wiązek w ramach serii.
"""

import os
import re
import io
import csv
import json
import sqlite3
import db_layer
import zipfile
import shutil
import urllib.parse
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from collections import defaultdict, deque


try:
    import pypdf
except ImportError:
    pypdf = None

try:
    from PIL import Image
except ImportError:
    Image = None

try:
    import extract_msg
except ImportError:
    extract_msg = None

import subprocess
import threading
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# STATIC_DIR — zasoby kodu (narzędzia typu SumatraPDF.exe); DATA_DIR — dane
# użytkownika (baza, Baza wiedzy). Zmienne ustawia launcher w buildzie Nuitka;
# w dev oba wskazują katalog repozytorium.
STATIC_DIR = os.environ.get("RU_STATIC_DIR") or BASE_DIR
DATA_DIR = os.environ.get("RU_DATA_DIR") or BASE_DIR
BAZA_WIEDZY_DIR = os.path.join(DATA_DIR, "Baza wiedzy")
BOM_IMAGES_DIR = os.path.join(BAZA_WIEDZY_DIR, "zdjecia_komponentow")
os.makedirs(BOM_IMAGES_DIR, exist_ok=True)
# Folder dokumentacji komponentów (katalogi, rysunki, specyfikacje producentów) —
# nie jest projektem PS; pliki indeksowane jako dokumentacja bez przypisania do PS.
KB_COMPONENTS_DIR = "Komponenty"
# Zdjęcia komponentów spakowane z aplikacją (build kopiuje tam zawartość
# BOM_IMAGES_DIR) — fallback, gdy lokalne zdjęcie nie istnieje w danych.
PACKAGED_IMAGES_DIR = os.path.join(STATIC_DIR, "zdjecia_komponentow")
DB_PATH = os.path.join(DATA_DIR, "rejestr_usterek.db")


def configure(db_path=None, base_dir=None):
    """Ustawia ścieżki modułu na podstawie konfiguracji aplikacji (jak backup_service.configure)."""
    global DB_PATH, BAZA_WIEDZY_DIR, BOM_IMAGES_DIR
    if base_dir:
        BAZA_WIEDZY_DIR = os.path.join(base_dir, "Baza wiedzy")
        BOM_IMAGES_DIR = os.path.join(BAZA_WIEDZY_DIR, "zdjecia_komponentow")
    if db_path:
        DB_PATH = db_path


def _kb_rel(path):
    """Ścieżka do zapisu w DB (zuken_pdf_schematics.filepath): względna względem
    BAZA_WIEDZY_DIR, gdy plik jest w Bazie wiedzy — baza jest wtedy przenośna
    między maszynami. Ścieżki spoza KB zostają absolutne."""
    if not path:
        return path
    try:
        p = os.path.normpath(str(path))
        if not os.path.isabs(p):
            return p
        try:
            rel = os.path.relpath(p, BAZA_WIEDZY_DIR)
            if not rel.startswith(".."):
                return rel
        except ValueError:
            pass  # inny dysk
        # Stara ścieżka absolutna z innej maszyny — wytnij po „Baza wiedzy\"
        norm = p.replace("/", "\\")
        i = norm.lower().rfind("baza wiedzy\\")
        if i >= 0:
            return norm[i + len("baza wiedzy\\"):]
    except Exception:
        pass
    return path


def _kb_abs(stored):
    """Ścieżka z DB → absolutna (do porównań z dyskiem/otwarcia pliku)."""
    if not stored:
        return stored
    s = str(stored)
    if os.path.isabs(s):
        return s
    return os.path.normpath(os.path.join(BAZA_WIEDZY_DIR, s))


# ═══════════════════════════════════════════════════════════════════
# KOMUNIKATY SERWEROWE (PL / EN / DE) — język przekazywany z route'ów
# ═══════════════════════════════════════════════════════════════════
ZS_MSG = {
    "noArtOrSrc": {"pl": "Brak numeru artykułu lub źródła obrazu.", "en": "Missing article number or image source.", "de": "Artikelnummer oder Bildquelle fehlt."},
    "dlErr": {"pl": "Błąd pobierania z URL (kod {c}, bajtów: {b}).", "en": "URL download error (code {c}, bytes: {b}).", "de": "URL-Downloadfehler (Code {c}, Bytes: {b})."},
    "connErr": {"pl": "Błąd połączenia: {e}", "en": "Connection error: {e}", "de": "Verbindungsfehler: {e}"},
    "b64Err": {"pl": "Błąd dekodowania Base64: {e}", "en": "Base64 decoding error: {e}", "de": "Base64-Dekodierungsfehler: {e}"},
    "badSrc": {"pl": "Nieobsługiwany format źródła obrazu.", "en": "Unsupported image source format.", "de": "Nicht unterstütztes Bildquellenformat."},
    "tooShort": {"pl": "Otrzymane dane są zbyt krótkie lub puste.", "en": "Received data is too short or empty.", "de": "Empfangene Daten sind zu kurz oder leer."},
    "notImage": {"pl": "Plik nie jest poprawnym obrazem ({e}).", "en": "File is not a valid image ({e}).", "de": "Datei ist kein gültiges Bild ({e})."},
    "noProposals": {"pl": "Nie znaleziono propozycji zdjęć w sieci.", "en": "No photo suggestions found on the web.", "de": "Keine Fotovorschläge im Netz gefunden."},
    "fetchedFrom": {"pl": "Pomyślnie pobrano zdjęcie z {d}.", "en": "Photo downloaded successfully from {d}.", "de": "Foto erfolgreich von {d} heruntergeladen."},
    "noneFetched": {"pl": "Żadna ze znalezionych grafik nie mogła zostać pobrana lub przetworzona.", "en": "None of the found images could be downloaded or processed.", "de": "Keines der gefundenen Bilder konnte heruntergeladen oder verarbeitet werden."},
    "noArt": {"pl": "Brak numeru artykułu.", "en": "Missing article number.", "de": "Artikelnummer fehlt."},
    "imgDeleted": {"pl": "Zdjęcie zostało pomyślnie usunięte.", "en": "Photo deleted successfully.", "de": "Foto erfolgreich gelöscht."},
    "alreadyRunning": {"pl": "Zadanie pobierania zdjęć już jest uruchomione.", "en": "The photo download task is already running.", "de": "Die Foto-Download-Aufgabe läuft bereits."},
    "noItems": {"pl": "Brak artykułów spełniających kryteria do pobrania (wszystkie mają już zdjęcia lub brak pasujących artykułów).", "en": "No articles match the download criteria (all already have photos or no matching articles).", "de": "Keine Artikel erfüllen die Download-Kriterien (alle haben bereits Fotos oder keine passenden Artikel)."},
    "started": {"pl": "Uruchomiono masowe pobieranie dla {n} artykułów.", "en": "Batch download started for {n} articles.", "de": "Stapel-Download für {n} Artikel gestartet."},
    "fileEmpty": {"pl": "Plik jest pusty lub niepoprawny.", "en": "File is empty or invalid.", "de": "Datei ist leer oder ungültig."},
    "importedConns": {"pl": "Zaimportowano {n} połączeń.", "en": "Imported {n} connections.", "de": "{n} Verbindungen importiert."},
    "importedWireLens": {"pl": "Zaktualizowano długości przewodów: {n} połączeń ({m} nazw z pliku).", "en": "Updated wire lengths: {n} connections ({m} wire names from file).", "de": "Leitungslängen aktualisiert: {n} Verbindungen ({m} Leitungsnamen aus der Datei)."},
    "connNoLengths": {"pl": "⚠️ Uwaga: kolumna Lenght jest w tym eksporcie pusta — wygeneruj raport w E3 ponownie po uzupełnieniu długości przewodów.", "en": "⚠️ Note: the Lenght column is empty in this export — regenerate the report from E3 after filling in wire lengths.", "de": "⚠️ Hinweis: Die Spalte Lenght ist in diesem Export leer — Bericht aus E3 neu erzeugen, nachdem die Leitungslängen eingetragen wurden."},
    "bomEmpty": {"pl": "Plik BOM jest pusty lub niepoprawny.", "en": "BOM file is empty or invalid.", "de": "BOM-Datei ist leer oder ungültig."},
    "importedBom": {"pl": "Zaimportowano {n} artykułów BOM ({m} przypisań aparatów).", "en": "Imported {n} BOM articles ({m} device assignments).", "de": "{n} BOM-Artikel importiert ({m} Gerätezuordnungen)."},
    "tipTe": {"pl": "Karta produktu TE.com (rysunki 2D/3D, specyfikacja i pinout)", "en": "TE.com product page (2D/3D drawings, spec and pinout)", "de": "TE.com-Produktseite (2D/3D-Zeichnungen, Spezifikation und Pinout)"},
    "tipMolex": {"pl": "Karta produktu na Molex.com", "en": "Product page on Molex.com", "de": "Produktseite auf Molex.com"},
    "tipLittelfuse": {"pl": "Szukaj produktu na Littelfuse.com", "en": "Search product on Littelfuse.com", "de": "Produkt auf Littelfuse.com suchen"},
    "tipAnderson": {"pl": "Szukaj na AndersonPower.com", "en": "Search on AndersonPower.com", "de": "Auf AndersonPower.com suchen"},
    "tipMta": {"pl": "Szukaj katalogu MTA Automotive", "en": "Search MTA Automotive catalog", "de": "MTA-Automotive-Katalog durchsuchen"},
    "tipVictron": {"pl": "Katalog Victron Energy", "en": "Victron Energy catalog", "de": "Victron-Energy-Katalog"},
    "tipTme": {"pl": "Katalog TME.eu (zdjęcia, karty PDF, dostępność)", "en": "TME.eu catalog (photos, PDF datasheets, availability)", "de": "TME.eu-Katalog (Fotos, PDF-Datenblätter, Verfügbarkeit)"},
    "tipMouser": {"pl": "Mouser Electronics (karty katalogowe komponentów)", "en": "Mouser Electronics (component datasheets)", "de": "Mouser Electronics (Bauteil-Datenblätter)"},
    "tipGoogle": {"pl": "Otwórz zdjęcia tego artykułu w Google Grafika (możesz skopiować i wkleić Ctrl+V)", "en": "Open images of this article in Google Images (copy & paste with Ctrl+V)", "de": "Bilder dieses Artikels in Google Bilder öffnen (Kopieren & Einfügen mit Strg+V)"},
    "noArtOrImg": {"pl": "Brak numeru artykułu lub danych obrazu.", "en": "Missing article number or image data.", "de": "Artikelnummer oder Bilddaten fehlen."},
    "e3sMissing": {"pl": "Plik projektu Zuken {v} nie istnieje.", "en": "Zuken project file {v} does not exist.", "de": "Zuken-Projektdatei {v} existiert nicht."},
    "sheetN": {"pl": "Arkusz {n}", "en": "Sheet {n}", "de": "Blatt {n}"},
    "sheetIndicated": {"pl": "Wskazany arkusz", "en": "Indicated sheet", "de": "Angegebenes Blatt"},
    "openedInMode": {"pl": "Otwarto schemat w {m} [{s}]", "en": "Opened schematic in {m} [{s}]", "de": "Schaltplan in {m} [{s}] geöffnet"},
    "launchErr": {"pl": "Błąd uruchamiania {m}: {e}", "en": "Failed to launch {m}: {e}", "de": "Fehler beim Starten von {m}: {e}"},
    "launchFail": {"pl": "Nie udało się uruchomić programu {m}.", "en": "Failed to launch {m}.", "de": "{m} konnte nicht gestartet werden."},
    "noSumatra": {"pl": "Nie odnaleziono programu SumatraPDF.", "en": "SumatraPDF not found.", "de": "SumatraPDF nicht gefunden."},
    "fileMissing": {"pl": "Plik {v} nie istnieje.", "en": "File {v} does not exist.", "de": "Datei {v} existiert nicht."},
    "openedSumatra": {"pl": "Otwarto w SumatraPDF na stronie {n}", "en": "Opened in SumatraPDF on page {n}", "de": "In SumatraPDF auf Seite {n} geöffnet"},
    "sumatraErr": {"pl": "Błąd uruchamiania SumatraPDF: {e}", "en": "Failed to launch SumatraPDF: {e}", "de": "Fehler beim Starten von SumatraPDF: {e}"},
    "openedAcrobat": {"pl": "Otwarto w Adobe Acrobat na stronie {n}", "en": "Opened in Adobe Acrobat on page {n}", "de": "In Adobe Acrobat auf Seite {n} geöffnet"},
    "openedDefault": {"pl": "Otwarto w domyślnej aplikacji systemu Windows", "en": "Opened in the default Windows application", "de": "In der Windows-Standardanwendung geöffnet"},
    "openedBrowser": {"pl": "Otwarto w domyślnej przeglądarce dokumentów", "en": "Opened in the default document viewer", "de": "Im Standard-Dokumentbetrachter geöffnet"},
    "pdfReadErr": {"pl": "Błąd odczytu PDF {f}: {e}", "en": "PDF read error {f}: {e}", "de": "PDF-Lesefehler {f}: {e}"},
    "indexedPdf": {"pl": "Zaindeksowano {p} arkuszy i {s} symboli.", "en": "Indexed {p} sheets and {s} symbols.", "de": "{p} Blätter und {s} Symbole indexiert."},
    "kbDirMissing": {"pl": "Katalog {v} nie istnieje.", "en": "Directory {v} does not exist.", "de": "Verzeichnis {v} existiert nicht."},
    "kbNoFiles": {"pl": "Folder projektu nie zawiera plików do przetworzenia (.xlsx, .pdf).", "en": "The project folder contains no files to process (.xlsx, .pdf).", "de": "Der Projektordner enthält keine zu verarbeitenden Dateien (.xlsx, .pdf)."},
    "kbBadPs": {"pl": "Niepoprawny numer projektu PS: {v}", "en": "Invalid PS project number: {v}", "de": "Ungültige PS-Projektnummer: {v}"},
    "kbNoUpload": {"pl": "Nie przesłano żadnego pliku.", "en": "No file was uploaded.", "de": "Es wurde keine Datei hochgeladen."},
    "kbMoveExists": {"pl": "W folderze docelowym istnieje już plik o nazwie: {v}", "en": "A file with this name already exists in the target folder: {v}", "de": "Im Zielordner existiert bereits eine Datei mit dem Namen: {v}"},
    "kbNotSchematic": {"pl": "Ten plik nie może być głównym schematem: {v}", "en": "This file cannot be the main schematic: {v}", "de": "Diese Datei kann nicht der Hauptschaltplan sein: {v}"},
    "kbNoMainFile": {"pl": "Brak głównego pliku do otwarcia dla projektu {v}.", "en": "No main file to open for project {v}.", "de": "Keine Hauptdatei zum Öffnen für Projekt {v}."},
    "kbBadSubdir": {"pl": "Niepoprawna nazwa podfolderu: {v}", "en": "Invalid subfolder name: {v}", "de": "Ungültiger Unterordnername: {v}"},
    "kbBadExt": {"pl": "Niedozwolony typ pliku: {v}. Dozwolone: .xlsx, .pdf, .e3s, .html, .xml, .csv, .json, .txt, .msg, .png, .jpg, .actp, .app, .docx", "en": "Unsupported file type: {v}. Allowed: .xlsx, .pdf, .e3s, .html, .xml, .csv, .json, .txt, .msg, .png, .jpg, .actp, .app, .docx", "de": "Nicht unterstützter Dateityp: {v}. Erlaubt: .xlsx, .pdf, .e3s, .html, .xml, .csv, .json, .txt, .msg, .png, .jpg, .actp, .app, .docx"},
    "e3sRegistered": {"pl": "Plik projektu E3 obecny — schemat można otwierać w Zuken E3.", "en": "E3 project file present — the schematic can be opened in Zuken E3.", "de": "E3-Projektdatei vorhanden — der Schaltplan kann in Zuken E3 geöffnet werden."},
    "ctrlRegistered": {"pl": "Raport/plik sterownika obecny — używany przy analizie ścieżki sygnału (parsowanie: Carnation HTML, Acetech PDF; Inomatic .app tylko rejestracja).", "en": "Controller report/file present — used for signal path analysis (parsing: Carnation HTML, Acetech PDF; Inomatic .app registration only).", "de": "Steuergerätebericht/-datei vorhanden — wird für die Signalpfadanalyse verwendet (Parsing: Carnation HTML, Acetech PDF; Inomatic .app nur Registrierung)."},
    "wireLong": {"pl": "wiązka długa / wzdłużna", "en": "long harness / longitudinal", "de": "langer Kabelbaum / längs"},
    "wireMid": {"pl": "wiązka średnia", "en": "medium harness", "de": "mittlerer Kabelbaum"},
    "wireLocal": {"pl": "odcinek lokalny", "en": "local segment", "de": "lokales Segment"},
    "wireShort": {"pl": "krótka zworka / mostek", "en": "short jumper / bridge", "de": "kurze Brücke"},
    "rTitle": {"pl": "Tytuł: {v}", "en": "Title: {v}", "de": "Titel: {v}"},
    "rInContent": {"pl": "W treści arkusza: {v}", "en": "In sheet content: {v}", "de": "Im Blattinhalt: {v}"},
    "rMainCircuit": {"pl": "Główny układ usterki: {v}", "en": "Main defect circuit: {v}", "de": "Hauptfehlerkreis: {v}"},
    "rRadioSheet": {"pl": "Dedykowany arkusz nagłośnienia radia samochodowego: ENTERTAIMENT RADIO (Arkusz 9)", "en": "Dedicated car radio audio sheet: ENTERTAIMENT RADIO (Sheet 9)", "de": "Dediziertes Blatt für Radio-Beschallung: ENTERTAIMENT RADIO (Blatt 9)"},
    "rRadioSpeakers": {"pl": "Arkusz zawiera głośniki radia (-304/-305) lub złącza X239/X240", "en": "Sheet contains radio speakers (-304/-305) or connectors X239/X240", "de": "Blatt enthält Radio-Lautsprecher (-304/-305) oder Stecker X239/X240"},
    "rRadioOem": {"pl": "Złącza OEM radia w kabinie (-QC5..-QC8 / X305)", "en": "OEM radio connectors in the cab (-QC5..-QC8 / X305)", "de": "OEM-Radio-Stecker in der Kabine (-QC5..-QC8 / X305)"},
    "rIntercomSheet": {"pl": "Dedykowany arkusz instalacji interkomu: INTERCOM (Arkusz 27)", "en": "Dedicated intercom installation sheet: INTERCOM (Sheet 27)", "de": "Dediziertes Interkom-Installationsblatt: INTERCOM (Blatt 27)"},
    "rIntercomDev": {"pl": "Arkusz zawiera głośniki interkomu (X45/X49) lub centralę -A101", "en": "Sheet contains intercom speakers (X45/X49) or central unit -A101", "de": "Blatt enthält Interkom-Lautsprecher (X45/X49) oder Zentrale -A101"},
    "rCarnationCab": {"pl": "Dedykowany arkusz głośnika komunikatów Carnation w kabinie: IONV MAP LIGHT SPEAKERS (Arkusz 13 / X244)", "en": "Dedicated Carnation message speaker sheet in cab: IONV MAP LIGHT SPEAKERS (Sheet 13 / X244)", "de": "Dediziertes Blatt für Carnation-Ansagen im Fahrerhaus: IONV MAP LIGHT SPEAKERS (Blatt 13 / X244)"},
    "rCarnationBox": {"pl": "Dedykowany arkusz głośnika komunikatów Carnation w przedziale pacjenta: PIR | PANIC (Arkusz 30 / X258)", "en": "Dedicated Carnation message speaker sheet in patient compartment: PIR | PANIC (Sheet 30 / X258)", "de": "Dediziertes Blatt für Carnation-Ansagen im Patientenraum: PIR | PANIC (Blatt 30 / X258)"},
    "rCarnationConn": {"pl": "Arkusz zawiera złącze głośnika Carnation (X244 w kabinie lub X258 w przedziale)", "en": "Sheet contains Carnation speaker connector (X244 in cab or X258 in compartment)", "de": "Blatt enthält Carnation-Lautsprecherstecker (X244 im Fahrerhaus oder X258 im Patientenraum)"},
    "rAudioSheet": {"pl": "Arkusz obwodów audio: {v}", "en": "Audio circuits sheet: {v}", "de": "Audioschaltkreis-Blatt: {v}"},
    "rAudioInst": {"pl": "Arkusz zawiera instalacje głośnikowe pojazdu", "en": "Sheet contains vehicle speaker installations", "de": "Blatt enthält Fahrzeug-Lautsprecherinstallationen"},
    "rSheetTopic": {"pl": "Temat arkusza: {v}", "en": "Sheet topic: {v}", "de": "Blattthema: {v}"},
    "rKeyConn": {"pl": "Kluczowe złącze wariantu/usterki: {v}", "en": "Key connector of variant/defect: {v}", "de": "Schlüsselstecker der Variante/des Mangels: {v}"},
    "rCircuitConn": {"pl": "Złącze obwodu: {v}", "en": "Circuit connector: {v}", "de": "Schaltkreis-Stecker: {v}"},
    "rDevice": {"pl": "Aparat: {v}", "en": "Device: {v}", "de": "Gerät: {v}"},
    "rSignal": {"pl": "Sygnał: {v}", "en": "Signal: {v}", "de": "Signal: {v}"},
    "rSchematic": {"pl": "Schemat ideowy obwodu funkcjonalnego", "en": "Functional circuit schematic", "de": "Funktionsschaltplan des Stromkreises"},
    "rDirectHit": {"pl": "Trafienie bezpośrednie (kluczowe złącze + właściwy obwód roboczy)", "en": "Direct hit (key connector + correct working circuit)", "de": "Direkter Treffer (Schlüsselstecker + richtiger Arbeitskreis)"},
    "rJoinSheet": {"pl": "Arkusz łączący kluczowe złącza ({n} złączy: {v})", "en": "Sheet connecting key connectors ({n} connectors: {v})", "de": "Blatt verbindet Schlüsselstecker ({n} Stecker: {v})"},
    "rMultiConn": {"pl": "Wielopunktowe złącza obwodu ({n} aparatów)", "en": "Multi-point circuit connectors ({n} devices)", "de": "Mehrpunkt-Schaltkreisstecker ({n} Geräte)"},
    "rTopology": {"pl": "Topologia wiązki zawiera złącze: {v}", "en": "Harness topology contains connector: {v}", "de": "Kabelbaum-Topologie enthält Stecker: {v}"},
    "rConnTable": {"pl": "Tabela złączy wiązki ({n} złączy)", "en": "Harness connector table ({n} connectors)", "de": "Kabelbaum-Steckertabelle ({n} Stecker)"},
    "rConnPinout": {"pl": "Rysunek złącza {v} z rozmieszczeniem pinów", "en": "Connector drawing {v} with pin layout", "de": "Steckerzeichnung {v} mit Pinbelegung"},
    "rExactPin": {"pl": "Arkusz zawiera dokładny punkt {v}", "en": "Sheet contains exact point {v}", "de": "Blatt enthält exakten Punkt {v}"},
    "batAux": {"pl": "Aux. Bat (Akumulator medyczny)", "en": "Aux. Bat (medical battery)", "de": "Aux. Bat (medizinische Batterie)"},
    "batChass": {"pl": "Chass. Batt (Akumulator podwozia)", "en": "Chass. Batt (chassis battery)", "de": "Chass. Batt (Fahrgestellbatterie)"},
    "batComms": {"pl": "Comms. Bat (Akumulator łączności)", "en": "Comms. Bat (comms battery)", "de": "Comms. Bat (Kommunikationsbatterie)"},
    "cut121": {"pl": "12.1V (ostrzeżenie) / 12.2V (powrót)", "en": "12.1V (warning) / 12.2V (recovery)", "de": "12,1 V (Warnung) / 12,2 V (Wiedereinschaltung)"},
    "cut120": {"pl": "12.0V (ostrzeżenie) / 12.2V (powrót)", "en": "12.0V (warning) / 12.2V (recovery)", "de": "12,0 V (Warnung) / 12,2 V (Wiedereinschaltung)"},
    "carnSpk": {"pl": "Głośniki komunikatów Carnation w kabinie (=CAB+MID-X244) oraz w przedziale medycznym (=BOX+WAA-X258) odtwarzają komunikaty głosowe i ostrzeżenia sterownika Carnation Genesis EVPSS (m.in. niezapięte pasy, otwarte drzwi, stan zasilania).", "en": "Carnation message speakers in the cab (=CAB+MID-X244) and patient compartment (=BOX+WAA-X258) play voice messages and warnings from the Carnation Genesis EVPSS controller (incl. unfastened seatbelts, open doors, power status).", "de": "Carnation-Ansagelautsprecher im Fahrerhaus (=CAB+MID-X244) und im Patientenraum (=BOX+WAA-X258) spielen Sprachmeldungen und Warnungen der Carnation-Genesis-EVPSS-Steuerung ab (u. a. nicht angelegte Gurte, offene Türen, Spannungsstatus)."},
    "carnOuts": {"pl": "Zidentyfikowano wyjścia sterownika: {v}.", "en": "Identified controller outputs: {v}.", "de": "Steuerungsausgänge identifiziert: {v}."},
    "carnIns": {"pl": "Sygnały wejściowe z pojazdu bazowego: {v}.", "en": "Input signals from the base vehicle: {v}.", "de": "Eingangssignale vom Basisfahrzeug: {v}."},
    "carnRules": {"pl": "Układ sterowany automatyką sterownika: reguły {v}.", "en": "Circuit controlled by controller automation: rules {v}.", "de": "Schaltung durch Steuerungsautomatik gesteuert: Regeln {v}."},
    "carnLoadShed": {"pl": "Aktywny system 3-stopniowego odcinania odbiorników (Load Shedding 1/2/3 po spadku napięcia Aux < 12.1V).", "en": "Active 3-stage load shedding system (Load Shedding 1/2/3 when Aux voltage drops < 12.1V).", "de": "Aktives 3-stufiges Lastabwurfsystem (Load Shedding 1/2/3 bei Aux-Spannung < 12,1 V)."},
    "carnFull": {"pl": "Zarejestrowano pełną konfigurację sterownika Carnation Genesis EVPSS (v{v}): 3 moduły wyjściowe ({o} wyjść O1.1-O3.16), {i} wejść cyfrowych auta bazowego, {r} reguł automatyki i {n} komunikatów.", "en": "Full Carnation Genesis EVPSS controller configuration registered (v{v}): 3 output modules ({o} outputs O1.1-O3.16), {i} digital inputs from the base vehicle, {r} automation rules and {n} messages.", "de": "Vollständige Konfiguration der Carnation-Genesis-EVPSS-Steuerung erfasst (v{v}): 3 Ausgangsmodule ({o} Ausgänge O1.1-O3.16), {i} digitale Eingänge des Basisfahrzeugs, {r} Automatikregeln und {n} Meldungen."},
    "revWarnTitle": {"pl": "Zmiana wiązki w trakcie serii (Poprawka drzwi)", "en": "Mid-series harness change (Door fix)", "de": "Kabelbaumänderung mitten in der Serie (Türkorrektur)"},
    "revWarnText": {"pl": "W projekcie {p} wprowadzono rewizję instalacji drzwi ({r}). Nowe złącza wiązki to m.in. =BOX+DPR-X121. Upewnij się, który numer seryjny/datę produkcji ma sprawdzany ambulans.", "en": "Project {p} introduced a door wiring revision ({r}). New harness connectors include =BOX+DPR-X121. Verify the serial number/production date of the ambulance being checked.", "de": "Im Projekt {p} wurde eine Türverdrahtungs-Revision ({r}) eingeführt. Neue Kabelbaumstecker sind u. a. =BOX+DPR-X121. Prüfen Sie die Seriennummer/das Produktionsdatum des zu prüfenden Krankenwagens."},
    "revInfoTitle": {"pl": "Dostępne rewizje wiązki dla tego projektu", "en": "Available harness revisions for this project", "de": "Verfügbare Kabelbaum-Revisionen für dieses Projekt"},
    "revInfoText": {"pl": "W bazie zarejestrowano wersję bazową ({b}) oraz nowszą rewizję ({n}).", "en": "The database contains the base version ({b}) and a newer revision ({n}).", "de": "In der Datenbank sind die Basisversion ({b}) und eine neuere Revision ({n}) registriert."},
    "sigUnnamed": {"pl": "ZASILANIE / SYGNAŁ BEZ NAZWY", "en": "POWER / UNNAMED SIGNAL", "de": "VERSORGUNG / UNBENANNTES SIGNAL"},
    "controllerRec": {"pl": "🧠 Logika sterownika {n}: {v}", "en": "🧠 {n} controller logic: {v}", "de": "🧠 Steuerungslogik {n}: {v}"},
    "reworkHit": {"pl": "⚠️ Rework dla złącza {n}: „{v}\" — pinout na produkcji może odbiegać od schematu, sprawdź listę reworków projektu.", "en": "⚠️ Rework registered for connector {n}: “{v}” — production pinout may differ from the schematic; check the project rework list.", "de": "⚠️ Rework für Stecker {n}: „{v}“ — der Produktions-Pinout kann vom Schaltplan abweichen; Rework-Liste des Projekts prüfen."},
    "acetechFull": {"pl": "Zarejestrowano konfigurację sterownika Acetech (konfig. nr {v}): {o} wyjść ({om} moduły), {i} wejść fizycznych/CAN, {r} funkcji automatyki (np. Low Power Mode).", "en": "Acetech controller configuration registered (config no. {v}): {o} outputs ({om} modules), {i} physical/CAN inputs, {r} automation functions (e.g. Low Power Mode).", "de": "Acetech-Steuerungskonfiguration erfasst (Konfig. Nr. {v}): {o} Ausgänge ({om} Module), {i} physikalische/CAN-Eingänge, {r} Automatikfunktionen (z. B. Low Power Mode)."},
    "ctrlDeclared": {"pl": "Zarejestrowano sterownik {n} (plik: {f}) — format raportu nie jest jeszcze parsowany; dokument jest przeszukiwany tekstowo.", "en": "Controller {n} registered (file: {f}) — report format is not parsed yet; the document is searched as text.", "de": "Steuergerät {n} registriert (Datei: {f}) — Berichtsformat wird noch nicht geparst; das Dokument wird als Text durchsucht."},
    "ctrlDetected": {"pl": "🧠 Sterownik: {n} — {f}", "en": "🧠 Controller: {n} — {f}", "de": "🧠 Steuergerät: {n} — {f}"},
    "ctrlDeclaredWarn": {"pl": "⚠️ Zadeklarowano sterownik {n} — brak parsowalnego raportu w folderze projektu (wskaż plik w menedżerze Bazy wiedzy).", "en": "⚠️ Controller {n} declared — no parseable report in the project folder (select the file in the Knowledge Base manager).", "de": "⚠️ Steuergerät {n} deklariert — kein parsbarer Bericht im Projektordner (Datei im Wissensdatenbank-Manager wählen)."},
    "ctrlNoneMsg": {"pl": "🧠 Sterownik: brak (zadeklarowano)", "en": "🧠 Controller: none (declared)", "de": "🧠 Steuergerät: keins (deklariert)"},
    "recFocusVariant": {"pl": "Ukierunkowano na Wariant {n}: {t}. Sprawdź dedykowane arkusze schematu i złącza poniżej.", "en": "Focused on Variant {n}: {t}. Check the dedicated schematic sheets and connectors below.", "de": "Fokus auf Variante {n}: {t}. Prüfen Sie die zugehörigen Schaltplanblätter und Stecker unten."},
    "recVariants": {"pl": "Uwzględniono {n} warianty naprawy dla tej usterki{h}. Poniżej rekomendowane arkusze powiązanych obwodów.", "en": "Considered {n} repair variants for this defect{h}. Recommended sheets of related circuits are below.", "de": "{n} Reparaturvarianten für diesen Mangel berücksichtigt{h}. Empfohlene Blätter der zugehörigen Stromkreise siehe unten."},
    "recHistory": {"pl": "Znaleziono w bazie wiedzy {n} sprawdzone warianty naprawy dla tej usterki{h}. Sprawdź szczegółowy opis i dołączone arkusze.", "en": "Found {n} proven repair variants for this defect in the knowledge base{h}. Check the detailed description and attached sheets.", "de": "{n} bewährte Reparaturvarianten für diesen Mangel in der Wissensdatenbank gefunden{h}. Detaillierte Beschreibung und angehängte Blätter prüfen."},
    "recCheckPower": {"pl": "Sprawdź obecność napięcia zasilania i masy na punktach początkowych i końcowych zidentyfikowanego obwodu.", "en": "Check supply voltage and ground at the start and end points of the identified circuit.", "de": "Versorgungsspannung und Masse an Anfangs- und Endpunkten des identifizierten Stromkreises prüfen."},
    "recCheckContinuity": {"pl": "Sprawdź ciągłość przewodów pomiędzy złączami pośrednimi (zwróć uwagę na kolory i numery żył).", "en": "Check wire continuity between intermediate connectors (note wire colors and core numbers).", "de": "Leitungsdurchgang zwischen Zwischensteckern prüfen (Aderfarben und -nummern beachten)."},
    "recCheckPlugs": {"pl": "Upewnij się, że wszystkie wtyczki wiązki są poprawnie zatrzaśnięte (brak wysuniętych pinów).", "en": "Ensure all harness plugs are properly latched (no backed-out pins).", "de": "Sicherstellen, dass alle Kabelbaumstecker korrekt eingerastet sind (keine zurückgedrückten Pins)."},
    "recBom": {"pl": "Zidentyfikowano {n} komponentów i złączek w BOM dla tego obwodu. Sprawdź numery katalogowe, zdjęcia oraz karty produktów dostawców poniżej.", "en": "Identified {n} components and connectors in the BOM for this circuit. Check part numbers, photos and supplier product pages below.", "de": "{n} Komponenten und Stecker in der Stückliste für diesen Stromkreis identifiziert. Artikelnummern, Fotos und Lieferanten-Produktseiten siehe unten."},
    "recPdfQ": {"pl": "Odnaleziono {n} arkuszy w schemacie PDF powiązanych z zapytaniem. Możesz otworzyć je bezpośrednio poniżej.", "en": "Found {n} sheets in the PDF schematic related to the query. You can open them directly below.", "de": "{n} Blätter im PDF-Schaltplan gefunden, die zur Abfrage passen. Sie können sie unten direkt öffnen."},
    "recPdfDev": {"pl": "Odnaleziono {n} arkuszy w schemacie PDF odpowiadających szukanemu aparatowi/przewodowi. Zobacz szczegóły w sekcji lokalizacji arkuszy.", "en": "Found {n} sheets in the PDF schematic matching the searched device/wire. See details in the sheet location section.", "de": "{n} Blätter im PDF-Schaltplan gefunden, die zum gesuchten Gerät/Leitung passen. Details im Abschnitt Blattlokalisierung."},
    "recNoMatch": {"pl": "Brak bezpośredniego dopasowania w schemacie Zuken dla tego hasła. Sprawdź oznaczenie złącza lub bezpiecznika bezpośrednio na schemacie PDF.", "en": "No direct match in the Zuken schematic for this term. Check the connector or fuse designation directly on the PDF schematic.", "de": "Kein direkter Treffer im Zuken-Schaltplan für diesen Begriff. Stecker- oder Sicherungsbezeichnung direkt im PDF-Schaltplan prüfen."},
    "psMissing": {"pl": "Nie podano numeru PS.", "en": "No PS number provided.", "de": "Keine PS-Nummer angegeben."},
    "wireN": {"pl": "Przewód {v}", "en": "Wire {v}", "de": "Leitung {v}"},
    "installCircuit": {"pl": "Obwód instalacji", "en": "Installation circuit", "de": "Installationsstromkreis"},
    "relayCtrl": {"pl": "Przekaźnik sterujący", "en": "Control relay", "de": "Steuerrelais"},
    "projectN": {"pl": "Projekt {v}", "en": "Project {v}", "de": "Projekt {v}"},
    "specialClient": {"pl": "Klient specjalny", "en": "Special client", "de": "Sonderkunde"},
    "alreadyIndexed": {"pl": "Schemat {v} jest już zaindeksowany (bez zmian).", "en": "Schematic {v} is already indexed (unchanged).", "de": "Schaltplan {v} ist bereits indexiert (unverändert)."},
    "docIndexed": {"pl": "Zaindeksowano treść dokumentu ({p} stron tekstu) — asystent będzie go przeszukiwał.", "en": "Document content indexed ({p} text pages) — the assistant will search it.", "de": "Dokumentinhalt indexiert ({p} Textseiten) — der Assistent durchsucht ihn."},
    "docRegistered": {"pl": "Zarejestrowano plik projektu (treść nie jest indeksowana).", "en": "Project file registered (content is not indexed).", "de": "Projektdatei registriert (Inhalt wird nicht indexiert)."},
    "docNoText": {"pl": "Nie udało się wyciągnąć tekstu z dokumentu.", "en": "Could not extract text from the document.", "de": "Text konnte nicht aus dem Dokument extrahiert werden."},
}

ZS_CSV_HEADERS = {
    "connectors": {
        "pl": ["Projekt PS", "Kod aparatu złącza", "Kod skrócony", "System", "Lokalizacja",
               "Opis lokalizacji", "Kod artykułu BOM", "Dostawca / Producent", "Opis katalogowy złącza",
               "Liczba pinów", "Pin", "Nazwa sygnału", "Numer przewodu", "Kolor",
               "Przekrój (mm2)", "Typ przewodu", "Urządzenie docelowe", "Pin docelowy", "Opis urządzenia docelowego"],
        "en": ["PS Project", "Connector device code", "Short code", "System", "Location",
               "Location description", "BOM article code", "Supplier / Manufacturer", "Connector catalog description",
               "Pin count", "Pin", "Signal name", "Wire number", "Color",
               "Cross-section (mm2)", "Wire type", "Target device", "Target pin", "Target device description"],
        "de": ["PS-Projekt", "Stecker-Gerätecode", "Kurzcode", "System", "Ort",
               "Ortsbeschreibung", "BOM-Artikelcode", "Lieferant / Hersteller", "Stecker-Katalogbeschreibung",
               "Pin-Anzahl", "Pin", "Signalname", "Leitungsnummer", "Farbe",
               "Querschnitt (mm2)", "Leitungstyp", "Zielgerät", "Ziel-Pin", "Zielgerät-Beschreibung"],
    },
    "fuses": {
        "pl": ["Projekt PS", "Bezpiecznik (Aparat)", "Kod skrócony", "Prąd znamionowy (A)", "Typ bezpiecznika",
               "Oprawka (-FH)", "Skrzynka / Blok", "System", "Lokalizacja", "Chronione sygnały i obwody",
               "Kod artykułu BOM", "Dostawca", "Opis katalogowy"],
        "en": ["PS Project", "Fuse (Device)", "Short code", "Rated current (A)", "Fuse type",
               "Holder (-FH)", "Box / Block", "System", "Location", "Protected signals and circuits",
               "BOM article code", "Supplier", "Catalog description"],
        "de": ["PS-Projekt", "Sicherung (Gerät)", "Kurzcode", "Nennstrom (A)", "Sicherungstyp",
               "Fassung (-FH)", "Kasten / Block", "System", "Ort", "Geschützte Signale und Stromkreise",
               "BOM-Artikelcode", "Lieferant", "Katalogbeschreibung"],
    },
    "relays": {
        "pl": ["Projekt PS", "Przekaźnik (Aparat)", "Kod skrócony", "Funkcja przekaźnika", "Typ / Model",
               "Dostawca", "Gniazdo / Podstawa", "System", "Lokalizacja", "Lokalizacja (opis)", "Pin / Rola",
               "Sygnał", "Numer przewodu", "Kolor", "Przekrój (mm2)", "Długość (mm)",
               "Aparat docelowy", "Pin docelowy", "Opis celu"],
        "en": ["PS Project", "Relay (Device)", "Short code", "Relay function", "Type / Model",
               "Supplier", "Socket / Base", "System", "Location", "Location (desc)", "Pin / Role",
               "Signal", "Wire number", "Color", "Cross-section (mm2)", "Length (mm)",
               "Target device", "Target pin", "Target description"],
        "de": ["PS-Projekt", "Relais (Gerät)", "Kurzcode", "Relaisfunktion", "Typ / Modell",
               "Lieferant", "Fassung / Sockel", "System", "Ort", "Ort (Beschr.)", "Pin / Rolle",
               "Signal", "Leitungsnummer", "Farbe", "Querschnitt (mm2)", "Länge (mm)",
               "Zielgerät", "Ziel-Pin", "Zielbeschreibung"],
    },
}

def zshdr(summary_type, lang="pl"):
    """Nagłówki CSV zestawienia w podanym języku (domyślnie PL)."""
    table = ZS_CSV_HEADERS.get(summary_type) or {}
    return table.get(lang) or table["pl"]

def zsmsg(key, lang="pl", **kw):
    """Komunikat w podanym języku (pl/en/de), domyślnie PL."""
    if lang not in ("pl", "en", "de"):
        lang = "pl"
    entry = ZS_MSG.get(key)
    if not entry:
        return key
    txt = entry.get(lang) or entry["pl"]
    return txt.format(**kw) if kw else txt


# ═══════════════════════════════════════════════════════════════════
# WBUDOWANY SŁOWNIK SKRÓTÓW I OZNACZEŃ (DIN EN 81346 / E3.SERIES)
# ═══════════════════════════════════════════════════════════════════
DEFAULT_GLOSSARY = [
    # Systemy (=)
    ("=CAB", "System", "Kabina pojazdu bazowego (szoferka / Fahrerhaus)", "Vehicle base cab"),
    ("=BOX", "System", "Zabudowa kontenerowa medyczna (Patientensalon)", "Ambulance box container"),
    ("=ACETECH", "System", "System sterowania i telematyki Acetech", "Acetech control & telematics"),
    ("=CHA", "System", "Podwozie i rama pojazdu (Chassis)", "Vehicle chassis"),
    
    # Lokalizacje (+)
    ("+PS", "Lokalizacja", "Przedział chorych / medyczny (Patientensalon)", "Patient saloon / medical compartment"),
    ("+MID", "Lokalizacja", "Moduł interkomu medycznego (Medical Intercom Device)", "Medical intercom device / speaker area"),
    ("+BOM", "Lokalizacja", "Panel dachowy / podsufitka (Bedienobermodul)", "Roof control module / ceiling console"),
    ("+BPRT", "Lokalizacja", "Drzwi prawe pasażera / personelu (Beifahrertür Rechts)", "Passenger / attendant side door right"),
    ("+BPLT", "Lokalizacja", "Drzwi lewe personelu (Begleitertür Links)", "Attendant side door left"),
    ("+TW", "Lokalizacja", "Ściana grodziowa (Trennwand)", "Bulkhead partition wall"),
    ("+TWL", "Lokalizacja", "Ściana grodziowa lewa (Trennwand Links)", "Bulkhead wall left"),
    ("+TWR", "Lokalizacja", "Ściana grodziowa prawa (Trennwand Rechts)", "Bulkhead wall right"),
    ("+TWM", "Lokalizacja", "Ściana grodziowa środek (Trennwand Mitte)", "Bulkhead wall middle"),
    ("+BSI", "Lokalizacja", "Złącze zabudowy / podstawa fotela", "Bodybuilder seat interface"),
    ("+RO3", "Lokalizacja", "Dach / podsufitka zabudowy (Roof)", "Ceiling / roof area"),
    ("+RO", "Lokalizacja", "Dach / podsufitka", "Roof area"),
    ("+MIK", "Lokalizacja", "Konsola środkowa / mikrofon (Mittelkonsole)", "Center console / microphone"),
    ("+ARL", "Lokalizacja", "Narożnik tylny lewy / oświetlenie tył lewy", "Rear corner left"),
    ("+ARR", "Lokalizacja", "Narożnik tylny prawy / oświetlenie tył prawy", "Rear corner right"),
    ("+ARM", "Lokalizacja", "Tył pojazdu środek", "Rear middle area"),
    ("+DPR", "Lokalizacja", "Drzwi boczne przesuwne prawe (Door Passenger Right)", "Side sliding door right"),
    ("+DPL", "Lokalizacja", "Drzwi boczne lewe", "Side door left"),
    ("+DRR", "Lokalizacja", "Drzwi tylne prawe (Door Rear Right)", "Rear door right"),
    ("+DRL", "Lokalizacja", "Drzwi tylne lewe (Door Rear Left)", "Rear door left"),
    ("+GND", "Lokalizacja", "Punkty masowe / magistrala masy (Ground)", "Ground / chassis earth points"),
    ("+BL1", "Lokalizacja", "Główny blok rozdzielczy zasilania 1", "Main power distribution block 1"),
    ("+BL2", "Lokalizacja", "Główny blok rozdzielczy zasilania 2", "Main power distribution block 2"),
    ("+REL", "Lokalizacja", "Panel przekaźników", "Relay board panel"),
    ("+BF", "Lokalizacja", "Panel elektryczny / rozdzielnia zabudowy (Bedienfeld)", "Box body electrical panel"),
    ("+BFC", "Lokalizacja", "Panel elektryczny w kabinie (Bedienfeld Cab)", "Cab electrical panel"),
    ("+NAK", "Lokalizacja", "Panel dodatkowy / konsola", "Auxiliary console"),

    # Urządzenia / Aparaty (-) wg DIN EN 81346
    ("-A", "Aparat", "Moduł elektroniczny / sterownik / urządzenie (np. Carnation, Ortus, KFG)", "Electronic module / ECU"),
    ("-X", "Aparat", "Złącze / wtyczka wiązki przewodów (Stecker)", "Connector / plug"),
    ("-FH", "Aparat", "Oprawka bezpiecznika (Fuse Holder)", "Fuse holder"),
    ("-F", "Aparat", "Bezpiecznik (Sicherung)", "Fuse"),
    ("-RT", "Aparat", "Przekaźnik (Relay)", "Relay"),
    ("-K", "Aparat", "Stycznik / przekaźnik mocy", "Power relay / contactor"),
    ("-S", "Aparat", "Włącznik / przycisk sterujący (Schalter)", "Switch / pushbutton"),
    ("-H", "Aparat", "Sygnalizator świetlny lub dźwiękowy", "Indicator light / optical signaling"),
    ("-E", "Aparat", "Urządzenie oświetleniowe / lampa (Beleuchtung, np. Whelen, AMX)", "Lighting unit / lamp"),
    ("-M", "Aparat", "Silnik elektryczny / wentylator / pompa (Motor)", "Electric motor / fan / pump"),
    ("-B", "Aparat", "Czujnik / przetwornik (Sensor)", "Sensor / transducer"),
    ("-W", "Aparat", "Wiązka przewodów / kabel zewnętrzny (Kabel)", "Wiring harness / external cable"),

    # Sygnały i linie audio / sterowania
    ("LT", "Sygnał", "Linia głośnika / audio (Lautsprecher)", "Speaker / audio line"),
    ("LT-CAB", "Sygnał", "Głośnik w kabinie kierowcy (Lautsprecher Cabine)", "Driver cab speaker line"),
    ("LT SALOON", "Sygnał", "Głośnik w przedziale medycznym (Lautsprecher Saloon)", "Patient saloon speaker line"),
    ("LT FH", "Sygnał", "Głośnik w szoferce (Lautsprecher Fahrerhaus)", "Driver cab speaker"),
    ("LT PR", "Sygnał", "Głośnik w przedziale chorych (Lautsprecher Patientenraum)", "Patient saloon speaker")
]

# Reguły terminologii pojazdu bazowego (schema_audit, wykrywacz D08):
# (termin, platformy gdzie poprawny [JSON], odpowiedniki na innych [JSON], notka)
DEFAULT_PLATFORM_TERMS = [
    ("KFG", '["VW_CRAFTER", "MAN_TGE"]', '{"MB_SPRINTER": "PSM"}',
     "Kundenspezifisches Funktionssteuergerät (VW/MAN) — w Sprinterze: PSM"),
    ("PSM", '["MB_SPRINTER"]', '{"VW_CRAFTER": "KFG", "MAN_TGE": "KFG"}',
     "Parameterizable Special Module (Mercedes Sprinter) — w VW/MAN: KFG"),
]


def get_db():
    return db_layer.connect(DB_PATH)


def init_zuken_tables():
    """Inicjalizuje tabele dla bazy Zuken i słownika skrótów."""
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT UNIQUE,
            project_name TEXT,
            client TEXT,
            ps_codes TEXT,
            revision_date TEXT,
            revision_name TEXT,
            total_connections INTEGER DEFAULT 0,
            imported_at TEXT,
            is_active INTEGER DEFAULT 1,
            notes TEXT
        );
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_connections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER,
            signal TEXT,
            from_device TEXT,
            from_component TEXT,
            from_pin TEXT,
            to_device TEXT,
            to_component TEXT,
            to_pin TEXT,
            wire_number TEXT,
            wire_type TEXT,
            wire_color TEXT,
            cross_section TEXT,
            cable_name TEXT,
            length TEXT,
            signal_name TEXT,
            FOREIGN KEY (project_id) REFERENCES zuken_projects (id) ON DELETE CASCADE
        );
    """)

    try:
        conn_cols = [r[1] for r in cur.execute("PRAGMA table_info(zuken_connections)").fetchall()]
        if "signal_name" not in conn_cols:
            cur.execute("ALTER TABLE zuken_connections ADD COLUMN signal_name TEXT;")
    except Exception:
        pass

    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_signal ON zuken_connections (signal);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_from_dev ON zuken_connections (from_device);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_to_dev ON zuken_connections (to_device);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_proj ON zuken_connections (project_id);")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_glossary (
            prefix TEXT PRIMARY KEY,
            category TEXT,
            desc_pl TEXT,
            desc_en TEXT
        );
    """)

    # Nazwy firmowe/robocze używane w zapytaniach do asystenta
    # ('gniazdo NAK' -> urządzenia z lokalizacji +NAK albo sygnałów EJECT/SHORELINE)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_query_aliases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phrase TEXT NOT NULL UNIQUE COLLATE NOCASE,
            terms TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now'))
        );
    """)

    # Słownik tłumaczeń tekstów ze schematów E3 (nazwy sygnałów, funkcje
    # urządzeń, tytuły arkuszy...) -> pl/en/de. Tabela systemowa: eksportowana
    # przez tools/export_migrations.py (SYSTEM_TABLES) i rozsyłana z updatem.
    # source='core' = wpisy paczkowe (z dev-bazy), 'local' = dopisane lokalnie
    # (migracja kasuje tylko 'core', więc lokalne przetrwają update).
    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_translations (
            form TEXT PRIMARY KEY,
            kind TEXT DEFAULT 'phrase',
            pl TEXT,
            en TEXT,
            de TEXT,
            sample TEXT,
            source TEXT DEFAULT 'core',
            auto INTEGER DEFAULT 0,
            updated_at TEXT
        );
    """)
    try:
        tcols = [r[1] for r in cur.execute("PRAGMA table_info(zuken_translations)").fetchall()]
        if "source" not in tcols:
            cur.execute("ALTER TABLE zuken_translations ADD COLUMN source TEXT DEFAULT 'core';")
        if "sample" not in tcols:
            cur.execute("ALTER TABLE zuken_translations ADD COLUMN sample TEXT;")
    except Exception:
        pass

    # Lokalna kolejka nietłumaczonych terminów (auto-zbierana przy
    # wyświetlaniu) — NIE jest eksportowana, każda instalacja ma swoją.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_term_unknown (
            form TEXT PRIMARY KEY,
            count INTEGER DEFAULT 1,
            first_seen TEXT,
            last_seen TEXT
        );
    """)

    # Tabele dla wektorowych schematów PDF wyeksportowanych z Zuken E3
    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_pdf_schematics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT UNIQUE,
            filepath TEXT,
            project_name TEXT,
            ps_code TEXT,
            revision_date TEXT,
            revision_name TEXT,
            total_pages INTEGER DEFAULT 0,
            file_size INTEGER DEFAULT 0,
            file_mtime REAL DEFAULT 0,
            is_active INTEGER DEFAULT 1,
            indexed_at TEXT
        );
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_pdf_sheets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            schematic_id INTEGER,
            page_number INTEGER,
            sheet_number TEXT,
            sheet_title TEXT,
            section_code TEXT,
            raw_text TEXT,
            FOREIGN KEY (schematic_id) REFERENCES zuken_pdf_schematics (id) ON DELETE CASCADE
        );
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_pdf_symbols (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            schematic_id INTEGER,
            sheet_id INTEGER,
            page_number INTEGER,
            symbol_type TEXT,
            symbol_name TEXT,
            symbol_clean TEXT,
            context_info TEXT,
            FOREIGN KEY (schematic_id) REFERENCES zuken_pdf_schematics (id) ON DELETE CASCADE,
            FOREIGN KEY (sheet_id) REFERENCES zuken_pdf_sheets (id) ON DELETE CASCADE
        );
    """)

    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_pdf_sym_clean ON zuken_pdf_symbols (symbol_clean);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_pdf_sym_name ON zuken_pdf_symbols (symbol_name);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_pdf_sym_sch ON zuken_pdf_symbols (schematic_id);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_pdf_sheets_sch ON zuken_pdf_sheets (schematic_id, page_number);")

    # Migracja: rozróżnienie dokumentów projektu — 'schematic' = schemat E3
    # (logika rewizji is_active), 'manual' = instrukcja/schemat urządzenia,
    # 'doc' = dokument tekstowy (.txt/.msg/.xlsx). 'category' = podfolder KB.
    try:
        cols = [r[1] for r in cur.execute("PRAGMA table_info(zuken_pdf_schematics)").fetchall()]
        if "doc_kind" not in cols:
            cur.execute("ALTER TABLE zuken_pdf_schematics ADD COLUMN doc_kind TEXT DEFAULT 'schematic';")
        if "category" not in cols:
            cur.execute("ALTER TABLE zuken_pdf_schematics ADD COLUMN category TEXT DEFAULT '';")
        cur.execute("UPDATE zuken_pdf_schematics SET doc_kind = 'schematic' WHERE doc_kind IS NULL OR doc_kind = '';")
    except Exception:
        pass

    # Cache pozycji etykiet urządzeń na stronach PDF (do parowania
    # bezpiecznik<->oprawka) — żeby nie ekstrahować tekstu przy każdym starcie
    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_pdf_labelpos (
            schematic_id INTEGER,
            page_number INTEGER,
            file_mtime REAL,
            labels_json TEXT,
            PRIMARY KEY (schematic_id, page_number)
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_pdf_textpos (
            schematic_id INTEGER,
            page_number INTEGER,
            file_mtime REAL,
            tokens_json TEXT,
            PRIMARY KEY (schematic_id, page_number)
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_pdf_arrowdir (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            schematic_id INTEGER,
            page_number INTEGER,
            device_clean TEXT,
            device_name TEXT,
            pin TEXT,
            direction TEXT,
            ref_text TEXT,
            signal TEXT,
            x REAL,
            y REAL,
            file_mtime REAL,
            ver INTEGER
        );
    """)
    # cache czysto odtwarzalny — przy zmianie algorytmu (brak kolumny ver
    # w starej wersji tabeli) wystarczy zbudować od nowa
    try:
        _cols = {r[1] for r in cur.execute("PRAGMA table_info(zuken_pdf_arrowdir)")}
        if "ver" not in _cols:
            cur.execute("DROP TABLE zuken_pdf_arrowdir")
            cur.execute("""
                CREATE TABLE zuken_pdf_arrowdir (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    schematic_id INTEGER,
                    page_number INTEGER,
                    device_clean TEXT,
                    device_name TEXT,
                    pin TEXT,
                    direction TEXT,
                    ref_text TEXT,
                    signal TEXT,
                    x REAL,
                    y REAL,
                    file_mtime REAL,
                    ver INTEGER
                );
            """)
    except sqlite3.OperationalError:
        pass
    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_ps_box_fuses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ps_code TEXT,
            box_name TEXT,
            cell TEXT,
            rating TEXT,
            out_dev TEXT,
            out_signal TEXT,
            feed_label TEXT,
            page_number INTEGER,
            pos_x REAL,
            pos_y REAL,
            confidence TEXT
        );
    """)

    # Tabele dla zestawienia materiałowego BOM (Bill of Material) i artykułów
    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_bom_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER,
            article_number TEXT,
            supplier TEXT,
            description TEXT,
            amount INTEGER DEFAULT 1,
            category TEXT,
            datasheet_url TEXT,
            local_image TEXT,
            notes TEXT,
            FOREIGN KEY (project_id) REFERENCES zuken_projects (id) ON DELETE CASCADE
        );
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_bom_devices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bom_item_id INTEGER,
            device_code TEXT,
            device_clean TEXT,
            function TEXT,
            FOREIGN KEY (bom_item_id) REFERENCES zuken_bom_items (id) ON DELETE CASCADE
        );
    """)

    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_bom_art ON zuken_bom_items (article_number);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_bom_sup ON zuken_bom_items (supplier);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_bom_cat ON zuken_bom_items (category);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_bom_proj ON zuken_bom_items (project_id);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_bom_dev_code ON zuken_bom_devices (device_code);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_bom_dev_clean ON zuken_bom_devices (device_clean);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_bom_dev_item ON zuken_bom_devices (bom_item_id);")

    # Manifest Bazy wiedzy: stan pliku (rozmiar, mtime) w chwili ostatniego
    # przetworzenia — pozwala wykryć nowe/zmienione pliki (także o tej samej nazwie).
    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_kb_files (
            ps_code TEXT NOT NULL,
            rel_path TEXT NOT NULL,
            kind TEXT,
            size INTEGER DEFAULT 0,
            mtime REAL DEFAULT 0,
            processed_at TEXT,
            PRIMARY KEY (ps_code, rel_path)
        );
    """)

    # Tabele dla zestawień technicznych per projekt PS (złącza z pinoutem, bezpieczniki, przekaźniki)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_ps_summaries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ps_code TEXT UNIQUE,
            project_name TEXT,
            client TEXT,
            connectors_count INTEGER DEFAULT 0,
            fuses_count INTEGER DEFAULT 0,
            relays_count INTEGER DEFAULT 0,
            generated_at TEXT,
            source_files TEXT
        );
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_ps_connectors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ps_code TEXT,
            device_code TEXT,
            device_clean TEXT,
            system TEXT,
            location TEXT,
            system_desc TEXT,
            location_desc TEXT,
            article_number TEXT,
            supplier TEXT,
            description TEXT,
            image_url TEXT,
            pin_count INTEGER DEFAULT 0,
            pins_json TEXT,
            FOREIGN KEY (ps_code) REFERENCES zuken_ps_summaries (ps_code) ON DELETE CASCADE
        );
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_ps_fuses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ps_code TEXT,
            device_code TEXT,
            device_clean TEXT,
            rating TEXT,
            fuse_type TEXT,
            article_number TEXT,
            supplier TEXT,
            description TEXT,
            holder_code TEXT,
            box_code TEXT,
            system TEXT,
            location TEXT,
            circuits TEXT,
            details_json TEXT,
            FOREIGN KEY (ps_code) REFERENCES zuken_ps_summaries (ps_code) ON DELETE CASCADE
        );
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_ps_relays (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ps_code TEXT,
            device_code TEXT,
            device_clean TEXT,
            function TEXT,
            relay_type TEXT,
            article_number TEXT,
            supplier TEXT,
            description TEXT,
            socket_code TEXT,
            system TEXT,
            location TEXT,
            contacts_json TEXT,
            FOREIGN KEY (ps_code) REFERENCES zuken_ps_summaries (ps_code) ON DELETE CASCADE
        );
    """)

    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_ps_conn_ps ON zuken_ps_connectors (ps_code);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_ps_conn_dev ON zuken_ps_connectors (device_clean);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_ps_fuse_ps ON zuken_ps_fuses (ps_code);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_ps_relay_ps ON zuken_ps_relays (ps_code);")

    # Ustawienia sterownika projektu: deklarowany typ ('AUTO'/'BRAK'/nazwa)
    # i opcjonalnie wskazany plik raportu (ścieżka względna w folderze PS)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_controller_settings (
            ps_code TEXT PRIMARY KEY,
            controller_type TEXT DEFAULT '',
            controller_file TEXT DEFAULT ''
        );
    """)
    cur.execute("PRAGMA table_info(zuken_controller_settings)")
    if "main_schematic" not in [r[1] for r in cur.fetchall()]:
        # plik wskazany przez użytkownika jako główny schemat projektu (nazwa pliku)
        cur.execute("ALTER TABLE zuken_controller_settings ADD COLUMN main_schematic TEXT DEFAULT '';")
    cur.execute("PRAGMA table_info(zuken_controller_settings)")
    if "main_e3s" not in [r[1] for r in cur.fetchall()]:
        # plik .e3s wskazany przez użytkownika jako główny projekt Zuken (nazwa pliku)
        cur.execute("ALTER TABLE zuken_controller_settings ADD COLUMN main_e3s TEXT DEFAULT '';")

    # Reworki wiązek per projekt PS (poprawki produkcyjne — np. zamiana pinów
    # w złączu po znalezieniu błędu na pilocie). pin_changes: JSON
    # [{"a": "16", "b": "17", "note": "Motor1↔Motor2"}, ...]
    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_reworks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ps_code TEXT,
            title TEXT,
            description TEXT,
            connector TEXT,
            pin_changes TEXT,
            vehicle_range TEXT,
            attachment TEXT,
            status TEXT DEFAULT 'open',
            created_at TEXT,
            updated_at TEXT
        );
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_reworks_ps ON zuken_reworks (ps_code);")

    # Zdjęcia reworków w dwóch sekcjach: side='bad' (stan błędny) / 'good' (po poprawce)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_rework_photos (
            id TEXT PRIMARY KEY,
            rework_id INTEGER NOT NULL,
            side TEXT NOT NULL DEFAULT 'bad',
            filename TEXT NOT NULL,
            data BLOB NOT NULL,
            created TEXT NOT NULL
        );
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_rework_ph ON zuken_rework_photos (rework_id);")

    # Kontrola schematów (schema_audit.py) — tabele SYSTEMOWE (eksport w
    # migracjach; source='local' przetrwa update). Łatki-nakładki na surowe
    # dane importu Zuken (połączenia, szyny, pary bezpiecznik-oprawka...),
    # dane projektu (pojazd bazowy, inżynier schematu) i reguły terminologii
    # platform (KFG = VW/MAN, PSM = Sprinter).
    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_data_patches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ps_code TEXT NOT NULL,
            kind TEXT NOT NULL,
            payload TEXT NOT NULL,
            status TEXT DEFAULT 'active',
            source TEXT DEFAULT 'core',
            issue_id INTEGER,
            note TEXT,
            created_by TEXT,
            created_at TEXT,
            updated_at TEXT,
            uid TEXT UNIQUE
        );
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_zuken_patches_ps ON zuken_data_patches (ps_code, kind, status);")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_ps_meta (
            ps_code TEXT PRIMARY KEY,
            base_vehicle TEXT DEFAULT '',
            engineer_name TEXT DEFAULT '',
            engineer_email TEXT DEFAULT '',
            updated_at TEXT
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS zuken_platform_terms (
            term TEXT PRIMARY KEY COLLATE NOCASE,
            platforms TEXT,
            equivalents TEXT,
            note TEXT,
            source TEXT DEFAULT 'core'
        );
    """)
    cur.executemany("""
        INSERT OR IGNORE INTO zuken_platform_terms (term, platforms, equivalents, note, source)
        VALUES (?, ?, ?, ?, 'core');
    """, DEFAULT_PLATFORM_TERMS)


    # Wypełnij / zaktualizuj domyślny słownik skrótów
    cur.executemany("""
        INSERT INTO zuken_glossary (prefix, category, desc_pl, desc_en)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(prefix) DO UPDATE SET
            category = excluded.category,
            desc_pl = excluded.desc_pl,
            desc_en = excluded.desc_en;
    """, DEFAULT_GLOSSARY)

    # Migracja: filepath w zuken_pdf_schematics -> względna względem
    # BAZA_WIEDZY_DIR (baza przenośna między maszynami). Absolutne spoza KB
    # zostają — resolver poradzi sobie markerem „Baza wiedzy\" lub basename.
    try:
        rows = cur.execute(
            "SELECT id, filepath FROM zuken_pdf_schematics").fetchall()
        for rid, fp in rows:
            rel = _kb_rel(fp)
            if rel != fp:
                cur.execute(
                    "UPDATE zuken_pdf_schematics SET filepath = ? WHERE id = ?",
                    (rel, rid))
    except Exception:
        pass

    conn.commit()
    conn.close()


# ═══════════════════════════════════════════════════════════════════
# PARSER PLIKÓW XLSX Z ZUKEN E3 (BEZ ZEWNĘTRZNYCH ZALEŻNOŚCI)
# ═══════════════════════════════════════════════════════════════════
def _clean_val(v):
    if v is None:
        return ""
    s = str(v).strip()
    if s.startswith(":"):
        s = s[1:].strip()
    return s


def parse_xlsx_fast(filepath):
    """
    Szybki parser pliku XLSX bez konieczności instalowania openpyxl/pandas.
    Korzysta z wbudowanego zipfile i xml.etree.
    Zwraca (metadata, list_of_rows).
    """
    with zipfile.ZipFile(filepath, "r") as z:
        sst = []
        if "xl/sharedStrings.xml" in z.namelist():
            tree = ET.fromstring(z.read("xl/sharedStrings.xml"))
            ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            for si in tree.findall("m:si", ns):
                text = "".join([t.text or "" for t in si.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")])
                sst.append(text)

        # Znajdź arkusz roboczy
        sheet_file = "xl/worksheets/sheet1.xml"
        if sheet_file not in z.namelist():
            for f in z.namelist():
                if f.startswith("xl/worksheets/sheet") and f.endswith(".xml"):
                    sheet_file = f
                    break

        tree = ET.fromstring(z.read(sheet_file))
        ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        rows_data = []

        for r in tree.findall("m:sheetData/m:row", ns):
            cells = {}
            for c in r.findall("m:c", ns):
                ref = c.get("r", "")
                col = "".join(filter(str.isalpha, ref))
                t = c.get("t")
                v = c.find("m:v", ns)
                val = v.text if v is not None else ""
                if t == "s" and val.isdigit():
                    idx = int(val)
                    val = sst[idx] if idx < len(sst) else ""
                cells[col] = val
            if any(cells.values()):
                rows_data.append(cells)

    return rows_data


def extract_project_info_from_filename(filename, raw_rows):
    """Wyodrębnia nazwę projektu, klienta, rewizję i powiązane numery PS."""
    fn_lower = filename.lower()
    
    # Rozpoznanie klienta
    client = "Inny"
    ps_codes = ""
    if "eoe" in fn_lower:
        client = "EOE - East of England Ambulance Service"
        ps_codes = "PS011871" # Domyślny PS dla aktualnej serii EoE
    elif "las" in fn_lower:
        client = "LAS - London Ambulance Service"
    elif "was" in fn_lower:
        client = "WAS Standard"

    # Wykrywanie nazwy projektu i rewizji z wierszy nagłówkowych
    proj_name = os.path.splitext(filename)[0]
    rev_date = ""
    rev_name = ""

    for r in raw_rows[:8]:
        for col, val in r.items():
            val_s = str(val).strip()
            if "project name:" in val_s.lower() or "connection list:" in val_s.lower():
                # w następnych kolumnach jest nazwa
                for next_col in ["B", "C", "D"]:
                    if r.get(next_col):
                        proj_name = r[next_col].strip()
                        break
            if "creation date:" in val_s.lower():
                for next_col in ["B", "C", "D"]:
                    if r.get(next_col):
                        rev_date = r[next_col].strip()
                        break

    # Próba wyciągnięcia daty z nazwy pliku jeśli brak
    date_match = re.search(r"(\d{1,2}[\._]\d{1,2}[\._]\d{4})", filename)
    if date_match and not rev_date:
        rev_date = date_match.group(1).replace("_", ".")

    # Konwersja daty na format ISO (YYYY-MM-DD) do pewnego sortowania
    iso_date = ""
    if rev_date:
        dm = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", rev_date)
        if dm:
            d, m, y = dm.groups()
            iso_date = f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
    if not iso_date:
        iso_date = rev_date if re.match(r"^\d{4}-\d{2}-\d{2}$", rev_date or "") else ""

    # Nazwa rewizji (np. "poprawka drzwi" lub "Wersja bazowa")
    if "poprawka_drzwi" in fn_lower or "drzwi" in fn_lower:
        rev_name = f"Poprawka instalacji drzwi ({rev_date or '2026'})"
    elif "2025" in filename:
        rev_name = f"Wersja bazowa serii ({rev_date or '2025'})"
    else:
        rev_name = f"Rewizja {rev_date}" if rev_date else "Wersja schematu"

    # Wykrywanie kodu PS z nazwy pliku lub folderu
    ps_match = re.search(r"(PS\d{4,})", filename, re.IGNORECASE)
    if ps_match and not ps_codes:
        ps_codes = ps_match.group(1).upper()

    return {
        "project_name": proj_name,
        "client": client,
        "ps_codes": ps_codes,
        "revision_date": iso_date,
        "revision_name": rev_name
    }


def import_zuken_xlsx(filepath, ps_code=None, lang="pl", has_wire_len_src=False):
    """Importuje plik XLSX z listy połączeń Zuken E3 do bazy SQLite."""
    filename = os.path.basename(filepath)
    raw_rows = parse_xlsx_fast(filepath)
    if not raw_rows:
        return 0, zsmsg("fileEmpty", lang)

    meta = extract_project_info_from_filename(filename, raw_rows)
    if ps_code:
        meta["ps_codes"] = ps_code


    # Wykrywanie wiersza nagłówkowego
    header_idx = -1
    col_map = {}
    is_format_a = False  # format z kolumną 'Signal' na początku
    is_format_b = False  # format z 'From Device designation' na początku

    for idx, r in enumerate(raw_rows[:15]):
        row_vals = {k: str(v).strip().lower() for k, v in r.items()}
        joined = " ".join(row_vals.values())
        if "signal" in joined and "device" in joined:
            header_idx = idx
            is_format_a = True
            break
        elif "device designation" in joined:
            header_idx = idx
            is_format_b = True
            break

    if header_idx == -1:
        # Domyślnie załóżmy wiersz 4 lub 6
        header_idx = 4
        is_format_a = True

    header_row = raw_rows[header_idx]

    conn = get_db()
    cur = conn.cursor()

    # Zapisz lub zaktualizuj wpis projektu
    cur.execute("""
        INSERT INTO zuken_projects (filename, project_name, client, ps_codes, revision_date, revision_name, imported_at, notes)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(filename) DO UPDATE SET
            project_name=excluded.project_name,
            client=excluded.client,
            ps_codes=excluded.ps_codes,
            revision_date=excluded.revision_date,
            revision_name=excluded.revision_name,
            imported_at=excluded.imported_at;
    """, (
        filename,
        meta["project_name"],
        meta["client"],
        meta["ps_codes"],
        meta["revision_date"],
        meta["revision_name"],
        datetime.now().isoformat(),
        f"Automatyczny import z {filename}"
    ))
    conn.commit()

    cur.execute("SELECT id FROM zuken_projects WHERE filename = ?", (filename,))
    project_id = cur.fetchone()[0]

    # Usuń stare połączenia dla tego projektu
    cur.execute("DELETE FROM zuken_connections WHERE project_id = ?", (project_id,))

    connections_to_insert = []

    # Parsowanie poszczególnych formatów Zukena
    for r in raw_rows[header_idx + 1:]:
        # Sprawdź czy to nie wiersz pusty
        if not any(r.values()):
            continue

        if is_format_a:
            # Format: A=Signal, B=Device From, C=Pin From, D=Device To, E=Pin To, F=Wire Num, G=Wire Type, H=Colour, I=Cross-sec, J=Cable, K=Length
            sig = _clean_val(r.get("A"))
            from_dev = _clean_val(r.get("B"))
            from_pin = _clean_val(r.get("C"))
            to_dev = _clean_val(r.get("D"))
            to_pin = _clean_val(r.get("E"))
            w_num = _clean_val(r.get("F"))
            w_type = _clean_val(r.get("G"))
            w_col = _clean_val(r.get("H"))
            w_cross = _clean_val(r.get("I"))
            w_cable = _clean_val(r.get("J"))
            w_len = _clean_val(r.get("K"))
            from_comp = ""
            to_comp = ""
            sig_name = ""
        else:
            # Format: A=Dev From, C=Comp From, D=Pin From, E=Dev To, G=Comp To, H=Pin To,
            # I=Wire/Signal Name (net), J=Function (nazwa sygnału), L=Type, M=Colour, N=Cross-sec, O=Cable, Q=Length
            from_dev = _clean_val(r.get("A"))
            from_comp = _clean_val(r.get("C"))
            from_pin = _clean_val(r.get("D"))
            to_dev = _clean_val(r.get("E"))
            to_comp = _clean_val(r.get("G"))
            to_pin = _clean_val(r.get("H"))
            sig = _clean_val(r.get("I"))
            sig_name = _clean_val(r.get("J"))
            w_type = _clean_val(r.get("L"))
            w_col = _clean_val(r.get("M"))
            w_cross = _clean_val(r.get("N"))
            w_cable = _clean_val(r.get("O"))
            w_num = ""
            w_len = _clean_val(r.get("Q"))

        # Ignoruj wiersze nagłówkowe powtórzone w arkuszu
        if "device" in from_dev.lower() or "signal" in sig.lower():
            continue

        if from_dev or to_dev or sig:
            connections_to_insert.append((
                project_id, sig, from_dev, from_comp, from_pin,
                to_dev, to_comp, to_pin, w_num, w_type, w_col,
                w_cross, w_cable, w_len, sig_name
            ))

    if connections_to_insert:
        cur.executemany("""
            INSERT INTO zuken_connections (
                project_id, signal, from_device, from_component, from_pin,
                to_device, to_component, to_pin, wire_number, wire_type,
                wire_color, cross_section, cable_name, length, signal_name
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """, connections_to_insert)

    cur.execute("UPDATE zuken_projects SET total_connections = ? WHERE id = ?", (len(connections_to_insert), project_id))
    conn.commit()
    conn.close()

    msg = zsmsg("importedConns", lang, n=len(connections_to_insert))
    # Kolumna „Lenght" istnieje w eksporcie, ale jest pusta — raport z E3
    # wygenerowano bez długości przewodów (trzeba go regenerować).
    hdr_vals = list(header_row.values())
    if header_idx > 0:
        hdr_vals += list(raw_rows[header_idx - 1].values())
    has_len_col = any("lenght" in str(v).lower() or "length" in str(v).lower()
                      for v in hdr_vals)
    if (has_len_col and not has_wire_len_src and connections_to_insert
            and not any(c[13] for c in connections_to_insert)):
        msg += " " + zsmsg("connNoLengths", lang)
    return len(connections_to_insert), msg


def import_wire_lengths_xlsx(filepath, ps_code=None, lang="pl"):
    """
    Import długości przewodów z tabeli „Właściwości przewodu" wklejonej z E3
    (np. „Przewody PS012732.xlsx"). Układ kolumn z widoku właściwości:
    A=nazwa przewodu/żyły, …, G=przekrój, H=średnica, I=kolor, J=nazwa sygnału,
    L=długość (np. „3590 mm"). Nagłówek opcjonalny — kolumny wykrywane też
    po etykietach („Długość"/„Length"/„Lenght", nazwa = pierwsza kolumna).
    Ustawia zuken_connections.length dla wierszy o pasującej nazwie sieci.
    Zwraca (liczba_zaktualizowanych_połączeń, komunikat).
    """
    raw_rows = parse_xlsx_fast(filepath)
    if not raw_rows:
        return 0, zsmsg("fileEmpty", lang)

    name_col, len_col = "A", "L"
    for r in raw_rows[:5]:
        for col, val in r.items():
            v = str(val or "").strip().lower()
            if v in ("długość", "dlugosc", "długość [mm]", "length", "lenght", "länge"):
                len_col = col
            elif v in ("przewód", "przewod", "wire", "nazwa", "name", "żyła", "zyla", "core", "ader"):
                name_col = col

    len_re = re.compile(r"^(\d+(?:[.,]\d+)?)\s*mm$", re.I)
    wire_len = {}
    for r in raw_rows:
        name = str(r.get(name_col, "") or "").strip()
        m = len_re.match(str(r.get(len_col, "") or "").strip())
        if not name or not m:
            continue
        val = m.group(1).replace(",", ".")
        try:
            f = float(val)
            val = str(int(f)) if f == int(f) else str(f)
        except ValueError:
            continue
        wire_len[name] = val  # przy duplikatach nazwy wygrywa ostatnia wartość

    if not wire_len:
        return 0, zsmsg("fileEmpty", lang)

    init_zuken_tables()
    conn = get_db()
    cur = conn.cursor()
    proj_ids = [r[0] for r in cur.execute(
        "SELECT id FROM zuken_projects WHERE ps_codes LIKE ?;",
        (f"%{ps_code}%",)).fetchall()] if ps_code else []
    if not proj_ids:
        conn.close()
        return 0, zsmsg("importedWireLens", lang, n=0, m=len(wire_len))

    ph = ",".join("?" for _ in proj_ids)
    updated = 0
    matched = 0
    for name, lv in wire_len.items():
        cur.execute(f"UPDATE zuken_connections SET length=? "
                    f"WHERE project_id IN ({ph}) AND (signal=? OR wire_number=?);",
                    [lv, *proj_ids, name, name])
        if cur.rowcount:
            matched += 1
            updated += cur.rowcount
    conn.commit()
    conn.close()
    return updated, zsmsg("importedWireLens", lang, n=updated, m=matched)


# ═══════════════════════════════════════════════════════════════════
# MODUŁ BOM (BILL OF MATERIAL) - ARTYKUŁY, ZŁĄCZA, DOSTAWCY, ZDJĘCIA
# ═══════════════════════════════════════════════════════════════════

def clean_device_code(code):
    """
    Czyści pełny kod aparatu Zukena (np. '=BOX+TWL-X52' lub '-X434') do formy bazowej (np. 'X52', 'X434', 'FH49').
    """
    if not code:
        return ""
    c = str(code).strip()
    if "-" in c:
        c = c.split("-")[-1]
    c = re.sub(r"^[=+\-:]+", "", c)
    c = c.rstrip("'\"").strip()
    return c


def categorize_bom_item(desc, code, supplier):
    """Klasyfikuje artykuł z BOM do czytelnej kategorii komponentów."""
    d = (desc or "").lower()
    s = (supplier or "").lower()
    c = (code or "").lower()

    if any(k in d for k in ["fuse box", "fuse holder", "gniazdo bezpiecznika", "oprawka bezpiecznika"]):
        return "Gniazdo / Skrzynka bezpieczników"
    elif any(k in d for k in ["housing", "obudowa", "złącze", "zlacze", "connector", "tab header", "mate-n-lok", "fastin"]):
        return "Złącze / Obudowa"
    elif any(k in d for k in ["terminal", "pin", "konektor", "styk", "contact", "receptacle wire"]):
        return "Pin / Terminal"
    elif any(k in d for k in ["receptacle", "plug"]):
        return "Złącze / Obudowa"
    elif "gniazdo" in d or "socket" in d:
        return "Gniazdo zasilające"
    elif "fuse" in d or "bezpiecznik" in d:
        return "Bezpiecznik"
    elif any(k in d for k in ["relay", "przekaźnik", "przekaznik", "stycznik"]):
        return "Przekaźnik"
    elif any(k in d for k in ["lampa", "light", "led", "blitzer", "scene", "beacon", "warning", "ostrzegawcza"]):
        return "Oświetlenie / Sygnalizacja"
    elif any(k in d for k in ["charger", "ładowarka", "ladowarka", "inverter", "przetwornica", "distribution block", "blok"]):
        return "Zasilanie / Rozdział mocy"
    elif any(k in d for k in ["switch", "przełącznik", "przelacznik", "button", "przycisk"]):
        return "Włącznik / Przełącznik"
    elif any(k in d for k in ["sensor", "czujnik", "camera", "kamera", "recorder", "rejestrator", "mikrofon", "mic", "radio", "acetech", "ortus", "satel", "kfg", "mdvs", "syrena", "siren"]):
        return "Moduł / Urządzenie"
    elif any(k in d for k in ["uchwyt", "wspornik", "mocowanie", "klips", "bracket", "cover", "pokrywa"]):
        return "Element montażowy"
    return "Inne komponenty"


def sanitize_article_code(code):
    """Zwraca bezpieczną nazwę pliku dla danego kodu artykułu."""
    if not code:
        return ""
    # Usuń znaki kontrolne i białe znaki (w tym \n, \r, \t) zastępując je podkreślnikiem
    sanitized = re.sub(r'[\x00-\x1f\x7f]', '_', str(code))
    # Usuń znaki niedozwolone w nazwach plików Windows
    sanitized = re.sub(r'[\\/*?:"<>|]', '_', sanitized)
    # Zamień spacje na podkreślniki
    sanitized = sanitized.replace(' ', '_')
    # Usuń wiodące/końcowe podkreślniki i spacje
    sanitized = sanitized.strip('_').strip()
    return sanitized


def _bom_image_url(fname, full_path):
    """URL zdjęcia z parametrem wersji po mtime pliku — podmiana zdjęcia
    zmienia URL, więc WebView2 nie poda starego obrazu z cache."""
    try:
        v = int(os.path.getmtime(full_path))
    except OSError:
        v = 0
    return f"/api/zuken/bom/image/{fname}?v={v}"


def resolve_bom_image_path(filename):
    """Pełna ścieżka do zdjęcia komponentu o podanej nazwie pliku.
    Szuka w lokalnym Baza wiedzy/zdjecia_komponentow i w katalogu
    spakowanym z aplikacją — wygrywa NOWSZY plik (mtime), przy remisie
    lokalny (update może dostarczyć świeższe zdjęcie niż stare pobrane)."""
    candidates = [
        os.path.join(d, filename)
        for d in (BOM_IMAGES_DIR, PACKAGED_IMAGES_DIR)
        if os.path.isdir(d) and os.path.isfile(os.path.join(d, filename))
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda p: os.path.getmtime(p))


def find_local_component_image(article_number):
    """
    Sprawdza, czy istnieje zdjęcie dla artykułu — w lokalnym
    Baza wiedzy/zdjecia_komponentow/ i w katalogu spakowanym z aplikacją
    (STATIC_DIR/zdjecia_komponentow); wygrywa nowszy plik (mtime).
    Zwraca ścieżkę względną URL (/api/zuken/bom/image/<filename>?v=<mtime>) lub None.
    """
    if not article_number:
        return None
    sanitized = sanitize_article_code(article_number)
    candidates = []

    for img_dir in (BOM_IMAGES_DIR, PACKAGED_IMAGES_DIR):
        if not os.path.isdir(img_dir):
            continue
        # Przeszukaj popularne rozszerzenia
        for ext in [".jpg", ".jpeg", ".png", ".webp", ".svg", ".gif"]:
            candidate = f"{sanitized}{ext}"
            full_path = os.path.join(img_dir, candidate)
            if os.path.isfile(full_path):
                candidates.append((candidate, full_path))

        # Sprawdź też dokładną nazwę w katalogu (case-insensitive)
        try:
            for fname in os.listdir(img_dir):
                name_without_ext, ext = os.path.splitext(fname)
                if name_without_ext.lower() == sanitized.lower() and ext.lower() in [".jpg", ".jpeg", ".png", ".webp", ".svg", ".gif"]:
                    full_path = os.path.join(img_dir, fname)
                    if (fname, full_path) not in candidates:
                        candidates.append((fname, full_path))
        except Exception:
            pass

    if not candidates:
        return None
    # lokalny katalog na liście pierwszy → przy jednakowym mtime wygrywa
    fname, full_path = max(candidates, key=lambda c: os.path.getmtime(c[1]))
    return _bom_image_url(fname, full_path)


def get_supplier_links(article_number, supplier="", lang="pl"):
    """
    Generuje bezpośrednie odnośniki do kart produktów u dostawców i dystrybutorów.
    """
    code = (article_number or "").strip()
    sup = (supplier or "").strip()
    sup_upper = sup.upper()

    links = []

    # 1. Producent (bezpośrednie karty katalogowe)
    if any(k in sup_upper for k in ["TE", "AMP", "DEUTSCH", "TYCO"]):
        links.append({
            "name": "TE Connectivity",
            "type": "manufacturer",
            "icon": "🏭",
            "url": f"https://www.te.com/usa-en/product-{code}.html",
            "tooltip": zsmsg("tipTe", lang)
        })
    elif "MOLEX" in sup_upper:
        links.append({
            "name": "Molex",
            "type": "manufacturer",
            "icon": "🏭",
            "url": f"https://www.molex.com/en-us/search?q={urllib.parse.quote_plus(code)}",
            "tooltip": zsmsg("tipMolex", lang)
        })
    elif "LITTELFUSE" in sup_upper:
        links.append({
            "name": "Littelfuse",
            "type": "manufacturer",
            "icon": "🏭",
            "url": f"https://www.littelfuse.com/search-results.aspx?q={urllib.parse.quote_plus(code)}",
            "tooltip": zsmsg("tipLittelfuse", lang)
        })
    elif "ANDERSON" in sup_upper:
        links.append({
            "name": "Anderson Power",
            "type": "manufacturer",
            "icon": "🏭",
            "url": f"https://www.andersonpower.com/us/en/search.html?q={urllib.parse.quote_plus(code)}",
            "tooltip": zsmsg("tipAnderson", lang)
        })
    elif "MTA" in sup_upper:
        links.append({
            "name": "MTA Automotive",
            "type": "manufacturer",
            "icon": "🏭",
            "url": f"https://www.google.com/search?q=MTA+automotive+{urllib.parse.quote_plus(code)}",
            "tooltip": zsmsg("tipMta", lang)
        })
    elif "VICTRON" in sup_upper:
        links.append({
            "name": "Victron Energy",
            "type": "manufacturer",
            "icon": "🏭",
            "url": f"https://www.victronenergy.pl/search?q={urllib.parse.quote_plus(code)}",
            "tooltip": zsmsg("tipVictron", lang)
        })

    # 2. Dystrybutorzy z natychmiastowym podglądem kart PDF, zdjęć i magazynu (Polska/Europa)
    links.append({
        "name": "TME.eu",
        "type": "distributor",
        "icon": "🛒",
        "url": f"https://www.tme.eu/pl/katalog/?search={urllib.parse.quote_plus(code)}",
        "tooltip": zsmsg("tipTme", lang)
    })
    links.append({
        "name": "Mouser",
        "type": "distributor",
        "icon": "🔍",
        "url": f"https://www.mouser.pl/c/?q={urllib.parse.quote_plus(code)}",
        "tooltip": zsmsg("tipMouser", lang)
    })

    # 3. Google Grafika 1-kliknięciem
    search_q = f"{sup} {code}".strip() if sup and sup != "Nieznany" else f"connector {code}"
    search_enc = urllib.parse.quote_plus(search_q)
    links.append({
        "name": "Google Grafika",
        "type": "images",
        "icon": "🖼️",
        "url": f"https://www.google.com/search?tbm=isch&q={search_enc}",
        "tooltip": zsmsg("tipGoogle", lang)
    })

    return links


def import_zuken_bom_xlsx(filepath, ps_code=None, lang="pl"):
    """
    Importuje zestawienie materiałowe BOM (Device-/Quantity-Bill of material) z Zukena do bazy SQLite.
    Zapisuje artykuły, dostawców, ilości oraz powiązania z aparatami (=BOX+... / -X...).
    """
    filename = os.path.basename(filepath)
    raw_rows = parse_xlsx_fast(filepath)
    if not raw_rows:
        return 0, 0, zsmsg("bomEmpty", lang)

    meta = extract_project_info_from_filename(filename, raw_rows)
    if ps_code:
        meta["ps_codes"] = ps_code

    conn = get_db()
    cur = conn.cursor()

    # Zapisz lub pobierz projekt
    cur.execute("""
        INSERT INTO zuken_projects (filename, project_name, client, ps_codes, revision_date, revision_name, imported_at, notes)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(filename) DO UPDATE SET
            project_name=excluded.project_name,
            client=excluded.client,
            ps_codes=excluded.ps_codes,
            revision_date=excluded.revision_date,
            revision_name=excluded.revision_name,
            imported_at=excluded.imported_at;
    """, (
        filename,
        meta["project_name"],
        meta["client"],
        meta["ps_codes"],
        meta["revision_date"],
        meta["revision_name"],
        datetime.now().isoformat(),
        f"Automatyczny import raportu BOM z {filename}"
    ))
    conn.commit()

    cur.execute("SELECT id FROM zuken_projects WHERE filename = ?", (filename,))
    project_id = cur.fetchone()[0]

    # Usuń poprzednie wpisy BOM dla tego projektu
    cur.execute("DELETE FROM zuken_bom_items WHERE project_id = ?", (project_id,))

    parsed_articles = []
    current_art = None

    start_row = 4
    for idx, r in enumerate(raw_rows[:10]):
        if "device designation" in str(r.get("B", "")).lower() or "function" in str(r.get("D", "")).lower():
            start_row = idx + 1
            break

    for r in raw_rows[start_row:]:
        amt_str = str(r.get("A", "")).strip()
        if amt_str and amt_str.isdigit():
            code = _clean_val(r.get("B"))
            desc = _clean_val(r.get("D"))
            # Poprawa typowych błędów znaków diakrytycznych
            desc = desc.replace("\ufffd", "ł").replace("zcze", "złącze")
            sup = _clean_val(r.get("J"))
            sup = sup.replace("\ufffd", "Ś")
            if sup.upper() in ["WA", "WA"]:
                sup = "WAŚ"
            elif sup.upper() in ["ZCZE", "ZCZE"]:
                sup = "Złącze"

            cat = categorize_bom_item(desc, code, sup)
            local_img = find_local_component_image(code)
            local_img_file = os.path.basename(local_img) if local_img else None

            current_art = {
                "article_number": code,
                "supplier": sup or "Nieznany",
                "description": desc,
                "amount": int(amt_str),
                "category": cat,
                "local_image": local_img_file,
                "devices": []
            }
            parsed_articles.append(current_art)
        elif current_art and r.get("B"):
            dev = _clean_val(r.get("B"))
            func = _clean_val(r.get("D"))
            if dev and not dev.lower().startswith("device"):
                current_art["devices"].append({
                    "device_code": dev,
                    "device_clean": clean_device_code(dev),
                    "function": func
                })

    total_devices = 0
    for art in parsed_articles:
        cur.execute("""
            INSERT INTO zuken_bom_items (project_id, article_number, supplier, description, amount, category, local_image)
            VALUES (?, ?, ?, ?, ?, ?, ?);
        """, (
            project_id,
            art["article_number"],
            art["supplier"],
            art["description"],
            art["amount"],
            art["category"],
            art["local_image"]
        ))
        item_id = cur.lastrowid

        dev_rows = [
            (item_id, d["device_code"], d["device_clean"], d["function"])
            for d in art["devices"]
        ]
        if dev_rows:
            cur.executemany("""
                INSERT INTO zuken_bom_devices (bom_item_id, device_code, device_clean, function)
                VALUES (?, ?, ?, ?);
            """, dev_rows)
            total_devices += len(dev_rows)

    conn.commit()
    conn.close()

    return len(parsed_articles), total_devices, zsmsg("importedBom", lang, n=len(parsed_articles), m=total_devices)


def _find_bom_components_for_devices_impl(device_codes, ps_code=None, lang="pl"):
    """
    Dla podanej listy kodów aparatów (np. ['=BOX+TWL-X52', '-X434', '=BOX+TWR-FH49'])
    odnajduje powiązane artykuły z BOM wraz z dostawcami, linkami i zdjęciami.
    """
    if not device_codes:
        return []

    search_codes = set()
    for d in device_codes:
        if not d:
            continue
        c_str = str(d).strip()
        search_codes.add(c_str)
        c_clean = clean_device_code(c_str)
        if c_clean:
            search_codes.add(c_clean)
            search_codes.add(f"-{c_clean}")

    if not search_codes:
        return []

    conn = get_db()
    cur = conn.cursor()

    placeholders = ",".join("?" for _ in search_codes)
    sql = f"""
        SELECT 
            i.id as item_id, i.article_number, i.supplier, i.description, i.amount, i.category, i.local_image,
            d.device_code, d.device_clean, d.function,
            p.project_name, p.revision_name
        FROM zuken_bom_devices d
        JOIN zuken_bom_items i ON d.bom_item_id = i.id
        JOIN zuken_projects p ON i.project_id = p.id
        WHERE (d.device_code IN ({placeholders}) OR d.device_clean IN ({placeholders}))
        ORDER BY i.category, i.supplier, i.article_number, i.id, d.id;
    """
    cur.execute(sql, list(search_codes) + list(search_codes))
    rows = cur.fetchall()

    grouped_items = {}
    for r in rows:
        art_num = r["article_number"]
        if art_num not in grouped_items:
            img_url = find_local_component_image(art_num)
            supplier = r["supplier"]
            grouped_items[art_num] = {
                "item_id": r["item_id"],
                "article_number": art_num,
                "supplier": supplier,
                "description": r["description"],
                "amount": r["amount"],
                "category": r["category"],
                "image_url": img_url,
                "has_image": bool(img_url),
                "supplier_links": get_supplier_links(art_num, supplier, lang=lang),
                "matched_devices": [],
                "project_rev": r["revision_name"]
            }
        dev_entry = {
            "device_code": r["device_code"],
            "device_clean": r["device_clean"],
            "function": r["function"]
        }
        if dev_entry not in grouped_items[art_num]["matched_devices"]:
            grouped_items[art_num]["matched_devices"].append(dev_entry)

    # Dla złączek poszukaj pasujących pinów/terminali z tego samego projektu BOM
    result_list = list(grouped_items.values())
    for item in result_list:
        if "Złącze" in item["category"] or "Obudowa" in item["category"]:
            conn_terms = []
            for term_type in ["MQS", "MCON", "MATE-N-LOK", "FASTIN", "DEUTSCH", "AMP", "TERMINAL"]:
                if term_type in item["description"].upper() or term_type in item["article_number"].upper():
                    cur.execute("""
                        SELECT article_number, supplier, description, local_image
                        FROM zuken_bom_items
                        WHERE category = 'Pin / Terminal' AND (description LIKE ? OR article_number LIKE ?)
                        ORDER BY id
                        LIMIT 4;
                    """, (f"%{term_type}%", f"%{term_type}%"))
                    for tr in cur.fetchall():
                        t_num = tr["article_number"]
                        conn_terms.append({
                            "article_number": t_num,
                            "supplier": tr["supplier"],
                            "description": tr["description"],
                            "image_url": find_local_component_image(t_num),
                            "supplier_links": get_supplier_links(t_num, tr["supplier"], lang=lang)
                        })
                    break
            item["related_terminals"] = conn_terms

    conn.close()
    return result_list


def _get_bom_catalog_impl(query="", supplier="", category="", ps_code="", has_image="", limit=100, offset=0, lang="pl"):
    """Zwraca listę artykułów z BOM z filtrowaniem i paginacją."""
    conn = get_db()
    cur = conn.cursor()

    conditions = []
    params = []

    if query:
        q_like = f"%{query.strip()}%"
        conditions.append("""
            (i.article_number LIKE ? OR i.description LIKE ? OR i.supplier LIKE ? OR
             EXISTS (SELECT 1 FROM zuken_bom_devices d WHERE d.bom_item_id = i.id AND (d.device_code LIKE ? OR d.device_clean LIKE ?)))
        """)
        params.extend([q_like, q_like, q_like, q_like, q_like])

    if supplier:
        conditions.append("i.supplier = ?")
        params.append(supplier.strip())

    if category:
        conditions.append("i.category = ?")
        params.append(category.strip())

    if has_image == "missing":
        conditions.append("(i.local_image IS NULL OR i.local_image = '')")
    elif has_image == "has":
        conditions.append("(i.local_image IS NOT NULL AND i.local_image != '')")

    where_clause = "WHERE " + " AND ".join(conditions) if conditions else ""

    cur.execute(f"SELECT COUNT(*) FROM zuken_bom_items i {where_clause};", params)
    total_count = cur.fetchone()[0]

    sql = f"""
        SELECT i.*, p.project_name, p.revision_name
        FROM zuken_bom_items i
        JOIN zuken_projects p ON i.project_id = p.id
        {where_clause}
        ORDER BY i.supplier, i.article_number, i.id
        LIMIT ? OFFSET ?;
    """
    cur.execute(sql, params + [limit, offset])
    rows = cur.fetchall()

    items = []
    for r in rows:
        art_num = r["article_number"]
        sup = r["supplier"]
        img_url = find_local_component_image(art_num)

        cur.execute("SELECT device_code, device_clean, function FROM zuken_bom_devices WHERE bom_item_id = ? ORDER BY id LIMIT 20;", (r["id"],))
        devs = [dict(d) for d in cur.fetchall()]

        items.append({
            "id": r["id"],
            "article_number": art_num,
            "supplier": sup,
            "description": r["description"],
            "amount": r["amount"],
            "category": r["category"],
            "image_url": img_url,
            "has_image": bool(img_url),
            "supplier_links": get_supplier_links(art_num, sup, lang=lang),
            "devices": devs,
            "project_name": r["project_name"],
            "revision_name": r["revision_name"]
        })

    conn.close()
    return {
        "items": items,
        "total": total_count,
        "limit": limit,
        "offset": offset
    }


def get_bom_suppliers():
    """Zwraca listę dostawców z liczbą artykułów."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT supplier, COUNT(*) as count
        FROM zuken_bom_items
        GROUP BY supplier
        ORDER BY count DESC, supplier ASC;
    """)
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


def get_bom_categories():
    """Zwraca listę kategorii artykułów z liczbą."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT category, COUNT(*) as count
        FROM zuken_bom_items
        GROUP BY category
        ORDER BY count DESC, category ASC;
    """)
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


def optimize_image_bytes(raw_bytes, max_size=800, quality=88):
    """
    Sprawdza poprawność obrazu za pomocą PIL, zamienia ewentualną przezroczystość
    (alfa) na estetyczne białe tło, skaluje z zachowaniem proporcji do max_size x max_size
    i kompresuje jako JPEG.
    Zwraca (zoptymalizowane_bajty, rozszerzenie).
    """
    if Image is None:
        return raw_bytes, "jpg"

    try:
        img = Image.open(io.BytesIO(raw_bytes))
    except Exception as e:
        raise ValueError(f"Niepoprawne dane obrazu: {e}")

    if img.width < 40 or img.height < 40:
        raise ValueError("Obraz jest zbyt mały (< 40px).")

    # Obsługa kanału alfa / przezroczystości (RGBA, LA, P z paletą przezroczystości)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        bg = Image.new("RGB", img.size, (255, 255, 255))
        alpha_img = img.convert("RGBA")
        bg.paste(alpha_img, mask=alpha_img.split()[3])
        img = bg
    else:
        img = img.convert("RGB")

    # Skalowanie jeśli którykolwiek wymiar przekracza max_size
    if max(img.width, img.height) > max_size:
        img.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)

    out = io.BytesIO()
    img.save(out, format="JPEG", quality=quality, optimize=True)
    return out.getvalue(), "jpg"


def save_component_image(article_number, image_bytes, ext="jpg", lang="pl"):
    """
    Zapisuje plik zdjęcia złączki/artykułu w Baza wiedzy/zdjecia_komponentow/,
    optymalizuje grafikę i aktualizuje referencje w tabelach zuken_bom_items oraz zuken_ps_connectors.
    """
    if not article_number or not image_bytes:
        return False, zsmsg("noArtOrImg", lang)

    os.makedirs(BOM_IMAGES_DIR, exist_ok=True)
    sanitized = sanitize_article_code(article_number)

    try:
        opt_bytes, clean_ext = optimize_image_bytes(image_bytes, max_size=800, quality=88)
    except Exception:
        clean_ext = ext.lstrip(".").lower()
        if clean_ext not in ["png", "jpg", "jpeg", "webp"]:
            clean_ext = "jpg"
        opt_bytes = image_bytes

    filename = f"{sanitized}.{clean_ext}"
    target_path = os.path.join(BOM_IMAGES_DIR, filename)

    with open(target_path, "wb") as f:
        f.write(opt_bytes)

    local_url = _bom_image_url(filename, target_path)

    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        UPDATE zuken_bom_items
        SET local_image = ?
        WHERE article_number = ?;
    """, (filename, article_number))
    cur.execute("""
        UPDATE zuken_ps_connectors
        SET image_url = ?
        WHERE article_number = ?;
    """, (local_url, article_number))
    conn.commit()
    conn.close()

    return True, local_url


def _fetch_candidates_from_engines(query_text, art_label, max_needed, seen, candidates):
    """Pomocnicza funkcja przeszukująca Yandex i Bing dla zadanego zapytania tekstowego."""
    if not query_text or len(candidates) >= max_needed:
        return

    # 1. Yandex
    enc_y = urllib.parse.quote_plus(query_text)
    try:
        req_y = urllib.request.Request(
            f"https://yandex.com/images/search?text={enc_y}",
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
        with urllib.request.urlopen(req_y, timeout=6) as resp_y:
            html_y = resp_y.read().decode("utf-8", errors="ignore")
        matches_y = re.findall(r'img_url=(https%3A%2F%2F[^&"]+)', html_y)
        for m in matches_y:
            clean_u = urllib.parse.unquote(m).strip()
            if not clean_u or clean_u in seen:
                continue
            low = clean_u.lower()
            if any(bad in low for bad in [".svg", ".gif", "favicon", "logo", "avatar", "blank", "profile-cover", "pressebox"]):
                continue
            seen.add(clean_u)
            parsed = urllib.parse.urlparse(clean_u)
            domain = parsed.netloc
            candidates.append({
                "url": clean_u,
                "thumb": clean_u,
                "domain": domain,
                "title": f"{art_label} ({domain})",
                "engine": "yandex"
            })
            if len(candidates) >= max_needed:
                return
    except Exception as e:
        print(f"[ZUKEN] Błąd wyszukiwania Yandex dla '{query_text}': {e}")

    # 2. Bing
    if len(candidates) < max_needed:
        enc_b = urllib.parse.quote_plus(query_text)
        try:
            req_b = urllib.request.Request(
                f"https://www.bing.com/images/search?q={enc_b}&form=HDRSC2",
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                    "Accept-Language": "pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7",
                }
            )
            with urllib.request.urlopen(req_b, timeout=6) as resp_b:
                html_b = resp_b.read().decode("utf-8", errors="ignore")
            murls = re.findall(r'murl&quot;:&quot;(http[^&]+)&quot;', html_b)
            turls = re.findall(r'turl&quot;:&quot;(http[^&]+)&quot;', html_b)

            for i, u in enumerate(murls):
                clean_u = u.replace("\\/", "/").strip()
                if not clean_u or clean_u in seen:
                    continue
                low = clean_u.lower()
                if any(bad in low for bad in [".svg", ".gif", "favicon", "logo", "avatar", "blank", "profile-cover", "pressebox"]):
                    continue
                seen.add(clean_u)
                thumb = turls[i].replace("\\/", "/").strip() if i < len(turls) else clean_u
                parsed = urllib.parse.urlparse(clean_u)
                domain = parsed.netloc
                candidates.append({
                    "url": clean_u,
                    "thumb": thumb or clean_u,
                    "domain": domain,
                    "title": f"{art_label} ({domain})",
                    "engine": "bing"
                })
                if len(candidates) >= max_needed:
                    return
        except Exception as e:
            print(f"[ZUKEN] Błąd wyszukiwania Bing dla '{query_text}': {e}")


def search_component_image_candidates(article_number, supplier="", category="", desc="", max_results=10, custom_query=""):
    """
    Wyszukuje w sieci propozycje zdjęć dla artykułu BOM z wykorzystaniem wielu silników (Yandex + Bing).
    Automatycznie normalizuje dystrybutorów (Conrad, Farnell, TME itp.) na faktycznych producentów (MTA, TE, Littelfuse).
    Dla przekaźników / gniazd przekaźnikowych (np. 8JA 003 526-002, 241 500 006) automatycznie wyszukuje kompatybilny
    przekaźnik samochodowy (np. Mini ISO 12V Hella 4RA lub Micro ISO 12V), a podstawy gniazd dodaje jako opcje uzupełniające.
    Zwraca listę słowników: [{"url": ..., "thumb": ..., "domain": ..., "title": ..., "engine": ...}]
    """
    art = (article_number or "").strip()
    c_query = (custom_query or "").strip()
    if not art and not c_query:
        return []

    sup = (supplier or "").strip()
    cat = (category or "").strip()
    desc_clean = (desc or "").strip()
    desc_upper = desc_clean.upper()
    art_upper = art.upper()
    cat_upper = cat.upper()

    # 1. Sprawdź czy to przekaźnik lub gniazdo przekaźnika w wiązce
    is_relay_context = any(r in cat_upper for r in ["PRZEKA", "RELAY", "RELAIS"])
    is_relay_socket = False
    if is_relay_context:
        if any(w in desc_upper for w in ["SOCKET", "PODSTAWA", "GNIAZDO", "FASSUNG", "HALTER", "CARRIER"]) or \
           "8JA 003 526" in art_upper or "241 500" in art_upper or "8JA" in art_upper:
            is_relay_socket = True
    elif any(w in desc_upper for w in ["RELAY SOCKET", "PODSTAWA PRZEKAZNIK", "PODSTAWA PRZEKAŹNIK", "GNIAZDO PRZEKAŹNIK", "GNIAZDO PRZEKAZNIK"]) or \
         "8JA 003 526" in art_upper or "241 500 006" in art_upper:
        is_relay_socket = True

    search_queries = []
    if c_query:
        search_queries.append(c_query)
    elif is_relay_socket:
        # W projektach wiązek w BOM znajduje się gniazdo/podstawa (np. 8JA 003 526-002, 241 500 006).
        # Użytkownik w widoku przekaźników chce widzieć faktyczny przekaźnik samochodowy pasujący do tego gniazda.
        if "MICRO" in desc_upper or "241 500" in art_upper:
            search_queries.append("przekaźnik samochodowy Micro ISO 12V")
            search_queries.append(f"{art} podstawa przekaźnika")
        else:
            search_queries.append("Hella 4RA przekaźnik samochodowy 12V")
            search_queries.append("przekaźnik samochodowy Mini ISO 12V")
            search_queries.append(f"{art} Relay Socket")
    else:
        # Normalizacja producenta vs dystrybutora
        KNOWN_DISTRIBUTORS = [
            "CONRAD", "CONRAD ELECTRONIC", "CONRAD ELECTRONIC SE", "FARNELL", "TME", 
            "RS COMPONENTS", "RS-COMPONENTS", "MOUSER", "DIGIKEY", "DIGI-KEY", "ARROW", "AVNET", "SOS ELECTRONIC"
        ]
        KNOWN_MANUFACTURERS = [
            "MTA", "LITTELFUSE", "TE CONNECTIVITY", "TE", "DEUTSCH", "HELLA", "BOSCH", 
            "DELPHI", "APTIV", "MOLEX", "NTE ELECTRONICS", "NTE", "LUMBERG", "AMPHENOL", "YAZAKI", "SUMITOMO"
        ]

        found_mfg = None
        for km in KNOWN_MANUFACTURERS:
            if re.search(r'\b' + re.escape(km) + r'\b', desc_upper):
                found_mfg = km
                break

        mfg = sup
        if any(d in (sup or "").upper() for d in KNOWN_DISTRIBUTORS) or not sup or sup.upper() in ["NIEZNANY", "GENERIC", "ZŁĄCZE"]:
            mfg = found_mfg or ""
        elif found_mfg and len(found_mfg) > len(mfg):
            mfg = found_mfg

        # Wyciągnij typowe słowa kluczowe (amperaż, typ obudowy/bezpiecznika)
        extra_keywords = []
        amp_match = re.search(r'(\d+[\.,]?\d*)\s*A\b', desc_clean, re.IGNORECASE)
        if amp_match:
            extra_keywords.append(f"{amp_match.group(1).replace(',', '.')}A")

        for kw in ["UNI", "UNIVAL", "MIDI", "MIDIVAL", "MEGA", "MEGAVAL", "MAXI", "MAXIVAL", "MINI", "MINIVAL"]:
            if re.search(r'\b' + kw + r'\b', desc_upper):
                extra_keywords.append(kw)
                break

        if "HOLDER" in desc_upper or "OPRAWKA" in desc_upper:
            extra_keywords.append("holder")
        elif "FUSE" in desc_upper or "BEZPIECZNIK" in cat_upper:
            extra_keywords.append("fuse")
        elif is_relay_context or "CONTACTOR" in desc_upper:
            extra_keywords.append("relay")
        elif "CONNECTOR" in desc_upper or "ZŁĄCZE" in cat_upper or "STECKER" in desc_upper:
            extra_keywords.append("connector")

        parts = [art]
        if mfg:
            parts.append(mfg)
        parts.extend(extra_keywords[:2])
        search_queries.append(" ".join(parts))

    candidates = []
    seen = set()

    for q_item in search_queries:
        if len(candidates) >= max_results:
            break
        _fetch_candidates_from_engines(q_item, art or q_item, max_results, seen, candidates)

    return candidates


def download_and_optimize_component_image(article_number, image_source, lang="pl"):
    """
    Pobiera zdjęcie (z URL http/https, base64 lub surowych bajtów), optymalizuje i zapisuje
    w Baza wiedzy/zdjecia_komponentow/<sanitized>.jpg oraz aktualizuje SQLite.
    Zwraca (sukces: bool, url_lub_komunikat: str, nazwa_pliku: str).
    """
    if not article_number or not image_source:
        return False, zsmsg("noArtOrSrc", lang), None

    raw_bytes = None

    # 1. Źródło to URL (http/https)
    if isinstance(image_source, str) and image_source.startswith("http"):
        try:
            req = urllib.request.Request(
                image_source,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                }
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                raw_bytes = resp.read()
            if len(raw_bytes) <= 800:
                return False, zsmsg("dlErr", lang, c=0, b=len(raw_bytes)), None
        except Exception as e:
            return False, zsmsg("connErr", lang, e=e), None

    # 2. Źródło to Base64
    elif isinstance(image_source, str) and ("base64," in image_source or len(image_source) > 200):
        import base64
        b64_str = image_source.split("base64,", 1)[1] if "base64," in image_source else image_source
        try:
            raw_bytes = base64.b64decode(b64_str)
        except Exception as e:
            return False, zsmsg("b64Err", lang, e=e), None

    # 3. Źródło to już bajty
    elif isinstance(image_source, bytes):
        raw_bytes = image_source
    else:
        return False, zsmsg("badSrc", lang), None

    if not raw_bytes or len(raw_bytes) < 400:
        return False, zsmsg("tooShort", lang), None

    # Optymalizacja przez PIL
    try:
        opt_bytes, ext = optimize_image_bytes(raw_bytes, max_size=800, quality=88)
    except Exception as e:
        return False, zsmsg("notImage", lang, e=e), None

    # Zapisz plik
    os.makedirs(BOM_IMAGES_DIR, exist_ok=True)
    sanitized = sanitize_article_code(article_number)
    filename = f"{sanitized}.{ext}"
    target_path = os.path.join(BOM_IMAGES_DIR, filename)

    with open(target_path, "wb") as f:
        f.write(opt_bytes)

    local_url = _bom_image_url(filename, target_path)

    # Aktualizacja bazy SQLite
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        UPDATE zuken_bom_items
        SET local_image = ?
        WHERE article_number = ?;
    """, (filename, article_number))

    cur.execute("""
        UPDATE zuken_ps_connectors
        SET image_url = ?
        WHERE article_number = ?;
    """, (local_url, article_number))

    conn.commit()
    conn.close()

    return True, local_url, filename


def auto_fetch_single_component_image(article_number, supplier="", category="", desc="", custom_query="", lang="pl"):
    """
    Automatycznie wyszukuje propozycje zdjęć i pobiera najlepsze poprawne zdjęcie.
    """
    candidates = search_component_image_candidates(article_number, supplier, category, desc, max_results=6, custom_query=custom_query)
    if not candidates:
        return False, None, zsmsg("noProposals", lang)

    for cand in candidates:
        url = cand["url"]
        ok, res_or_err, filename = download_and_optimize_component_image(article_number, url, lang=lang)
        if ok:
            return True, res_or_err, zsmsg("fetchedFrom", lang, d=cand["domain"])

    return False, None, zsmsg("noneFetched", lang)


def delete_component_image(article_number, lang="pl"):
    """
    Usuwa lokalne zdjęcie komponentu z Bazy wiedzy oraz czyści wpisy w SQLite.
    """
    if not article_number:
        return False, zsmsg("noArt", lang)

    sanitized = sanitize_article_code(article_number)
    removed_any = False

    if os.path.isdir(BOM_IMAGES_DIR):
        for fname in os.listdir(BOM_IMAGES_DIR):
            name_no_ext, _ = os.path.splitext(fname)
            if name_no_ext.lower() == sanitized.lower():
                try:
                    os.remove(os.path.join(BOM_IMAGES_DIR, fname))
                    removed_any = True
                except Exception as e:
                    print(f"[ZUKEN] Błąd usuwania pliku {fname}: {e}")

    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        UPDATE zuken_bom_items
        SET local_image = NULL
        WHERE article_number = ?;
    """, (article_number,))
    cur.execute("""
        UPDATE zuken_ps_connectors
        SET image_url = ''
        WHERE article_number = ?;
    """, (article_number,))
    conn.commit()
    conn.close()

    return True, zsmsg("imgDeleted", lang)


# ═══════════════════════════════════════════════════════════════════
# MENEDŻER MASOWEGO POBIERANIA ZDJĘĆ W TLE (BATCH DOWNLOADER)
# ═══════════════════════════════════════════════════════════════════

BATCH_IMAGE_STATE = {
    "is_running": False,
    "should_stop": False,
    "total": 0,
    "processed": 0,
    "success": 0,
    "failed": 0,
    "skipped": 0,
    "current_article": "",
    "current_supplier": "",
    "status_message": "Bezczynny",
    "status_key": "batchIdle",
    "status_params": {},
    "start_time": None,
    "end_time": None,
    "recent_results": []  # max 20 elementów
}
_batch_lock = threading.Lock()


def get_batch_image_download_status():
    """Zwraca kopię aktualnego stanu masowego pobierania zdjęć."""
    with _batch_lock:
        st = dict(BATCH_IMAGE_STATE)
        st["recent_results"] = list(BATCH_IMAGE_STATE["recent_results"])
        return st


def stop_batch_image_download():
    """Wysyła sygnał zatrzymania masowego pobierania."""
    with _batch_lock:
        if BATCH_IMAGE_STATE["is_running"]:
            BATCH_IMAGE_STATE["should_stop"] = True
            BATCH_IMAGE_STATE["status_message"] = "Zatrzymywanie..."
            BATCH_IMAGE_STATE["status_key"] = "batchStopping"
            BATCH_IMAGE_STATE["status_params"] = {}
            return True, "Wysłano sygnał zatrzymania zadania."
        return False, "Żadne zadanie masowe nie jest obecnie uruchomione."


def _batch_download_worker(items, delay_sec=1.0):
    global BATCH_IMAGE_STATE
    try:
        for idx, it in enumerate(items):
            with _batch_lock:
                if BATCH_IMAGE_STATE["should_stop"]:
                    BATCH_IMAGE_STATE["status_message"] = "Zatrzymano przez użytkownika."
                    BATCH_IMAGE_STATE["status_key"] = "batchStopped"
                    BATCH_IMAGE_STATE["status_params"] = {}
                    break
                BATCH_IMAGE_STATE["processed"] = idx + 1
                BATCH_IMAGE_STATE["current_article"] = it["article_number"]
                BATCH_IMAGE_STATE["current_supplier"] = it.get("supplier") or ""
                BATCH_IMAGE_STATE["status_message"] = f"Pobieranie {idx+1}/{len(items)}: {it['article_number']}"
                BATCH_IMAGE_STATE["status_key"] = "batchFetching"
                BATCH_IMAGE_STATE["status_params"] = {"n": idx + 1, "m": len(items), "a": it["article_number"]}

            art = it["article_number"]
            sup = it.get("supplier") or ""
            cat = it.get("category") or ""
            desc = it.get("description") or ""

            # Sprawdź czy artykuł ma już zdjęcie
            if find_local_component_image(art):
                with _batch_lock:
                    BATCH_IMAGE_STATE["skipped"] += 1
                continue

            ok, img_url, msg = auto_fetch_single_component_image(art, sup, cat, desc)

            with _batch_lock:
                if ok:
                    BATCH_IMAGE_STATE["success"] += 1
                    BATCH_IMAGE_STATE["recent_results"].insert(0, {
                        "article_number": art,
                        "supplier": sup,
                        "success": True,
                        "image_url": img_url,
                        "time": datetime.now().strftime("%H:%M:%S")
                    })
                else:
                    BATCH_IMAGE_STATE["failed"] += 1
                    BATCH_IMAGE_STATE["recent_results"].insert(0, {
                        "article_number": art,
                        "supplier": sup,
                        "success": False,
                        "message": msg,
                        "time": datetime.now().strftime("%H:%M:%S")
                    })
                if len(BATCH_IMAGE_STATE["recent_results"]) > 20:
                    BATCH_IMAGE_STATE["recent_results"].pop()

            time.sleep(delay_sec)

        with _batch_lock:
            if not BATCH_IMAGE_STATE["should_stop"]:
                BATCH_IMAGE_STATE["status_message"] = f"Zakończono. Pobrano pomyślnie: {BATCH_IMAGE_STATE['success']} zdjęć."
                BATCH_IMAGE_STATE["status_key"] = "batchDone"
                BATCH_IMAGE_STATE["status_params"] = {"n": BATCH_IMAGE_STATE["success"]}
            BATCH_IMAGE_STATE["is_running"] = False
            BATCH_IMAGE_STATE["end_time"] = datetime.now().isoformat()
    except Exception as e:
        with _batch_lock:
            BATCH_IMAGE_STATE["is_running"] = False
            BATCH_IMAGE_STATE["status_message"] = f"Wystąpił błąd zadania: {e}"
            BATCH_IMAGE_STATE["status_key"] = "batchError"
            BATCH_IMAGE_STATE["status_params"] = {"e": str(e)}


def get_batch_target_items(scope="all", ps_code=None, category=None, only_missing=True):
    """
    Zwraca zdeduplikowaną listę unikalnych komponentów do pobrania zdjęć dla danego zakresu.
    Obsługuje zakresy: 'current_ps', 'fuses_relays', 'connectors', 'all'.
    """
    conn = get_db()
    cur = conn.cursor()

    items = []
    seen = set()

    eff_scope = scope or "all"
    if ps_code and (eff_scope == "all" or eff_scope == "current_ps"):
        eff_scope = "current_ps"
    elif category:
        if "BEZPIECZNIK" in category.upper() or "PRZEKAŹNIK" in category.upper():
            eff_scope = "fuses_relays"
        elif "ZŁĄCZE" in category.upper():
            eff_scope = "connectors"

    if eff_scope == "current_ps" and ps_code:
        sql = """
            SELECT DISTINCT article_number, supplier, 'Złącze' as category, description
            FROM zuken_ps_connectors WHERE ps_code = ? AND article_number IS NOT NULL AND TRIM(article_number) != ''
            UNION
            SELECT DISTINCT article_number, supplier, 'Bezpiecznik' as category, description
            FROM zuken_ps_fuses WHERE ps_code = ? AND article_number IS NOT NULL AND TRIM(article_number) != ''
            UNION
            SELECT DISTINCT article_number, supplier, 'Przekaźnik' as category, description
            FROM zuken_ps_relays WHERE ps_code = ? AND article_number IS NOT NULL AND TRIM(article_number) != ''
        """
        cur.execute(sql, (ps_code, ps_code, ps_code))
        raw = [dict(r) for r in cur.fetchall()]

    elif eff_scope == "fuses_relays":
        sql = """
            SELECT DISTINCT article_number, supplier, category, description
            FROM zuken_bom_items
            WHERE article_number IS NOT NULL AND TRIM(article_number) != ''
              AND (
                  category IN ('Bezpiecznik', 'Gniazdo / Skrzynka bezpieczników', 'Przekaźnik')
                  OR description LIKE '%Fuse%'
                  OR description LIKE '%Relay%'
                  OR description LIKE '%Bezpiecznik%'
                  OR description LIKE '%Przekaźnik%'
              )
            UNION
            SELECT DISTINCT article_number, supplier, 'Bezpiecznik' as category, description
            FROM zuken_ps_fuses WHERE article_number IS NOT NULL AND TRIM(article_number) != ''
            UNION
            SELECT DISTINCT article_number, supplier, 'Przekaźnik' as category, description
            FROM zuken_ps_relays WHERE article_number IS NOT NULL AND TRIM(article_number) != ''
        """
        cur.execute(sql)
        raw = [dict(r) for r in cur.fetchall()]

    elif eff_scope == "connectors":
        sql = """
            SELECT DISTINCT article_number, supplier, category, description
            FROM zuken_bom_items
            WHERE article_number IS NOT NULL AND TRIM(article_number) != ''
              AND (category LIKE '%Złącze%' OR category LIKE '%Obudowa%' OR description LIKE '%Stecker%' OR description LIKE '%Connector%')
            UNION
            SELECT DISTINCT article_number, supplier, 'Złącze' as category, description
            FROM zuken_ps_connectors WHERE article_number IS NOT NULL AND TRIM(article_number) != ''
        """
        cur.execute(sql)
        raw = [dict(r) for r in cur.fetchall()]

    else:
        sql = """
            SELECT DISTINCT article_number, supplier, category, description
            FROM zuken_bom_items
            WHERE article_number IS NOT NULL AND TRIM(article_number) != ''
            UNION
            SELECT DISTINCT article_number, supplier, 'Złącze' as category, description
            FROM zuken_ps_connectors WHERE article_number IS NOT NULL AND TRIM(article_number) != ''
            UNION
            SELECT DISTINCT article_number, supplier, 'Bezpiecznik' as category, description
            FROM zuken_ps_fuses WHERE article_number IS NOT NULL AND TRIM(article_number) != ''
            UNION
            SELECT DISTINCT article_number, supplier, 'Przekaźnik' as category, description
            FROM zuken_ps_relays WHERE article_number IS NOT NULL AND TRIM(article_number) != ''
        """
        cur.execute(sql)
        raw = [dict(r) for r in cur.fetchall()]

    conn.close()

    for it in raw:
        art = (it.get("article_number") or "").strip()
        if art and art not in seen:
            seen.add(art)
            if only_missing and find_local_component_image(art):
                continue
            items.append(it)

    return items


def start_batch_image_download(ps_code=None, category=None, scope=None, only_missing=True, delay_sec=1.0, lang="pl"):
    """
    Uruchamia masowe pobieranie brakujących zdjęć w osobnym wątku.
    """
    global BATCH_IMAGE_STATE
    with _batch_lock:
        if BATCH_IMAGE_STATE["is_running"]:
            return False, zsmsg("alreadyRunning", lang)

    final_items = get_batch_target_items(scope=scope or "all", ps_code=ps_code, category=category, only_missing=only_missing)

    if not final_items:
        return False, zsmsg("noItems", lang)

    with _batch_lock:
        BATCH_IMAGE_STATE["is_running"] = True
        BATCH_IMAGE_STATE["should_stop"] = False
        BATCH_IMAGE_STATE["total"] = len(final_items)
        BATCH_IMAGE_STATE["processed"] = 0
        BATCH_IMAGE_STATE["success"] = 0
        BATCH_IMAGE_STATE["failed"] = 0
        BATCH_IMAGE_STATE["skipped"] = 0
        BATCH_IMAGE_STATE["current_article"] = ""
        BATCH_IMAGE_STATE["current_supplier"] = ""
        BATCH_IMAGE_STATE["status_message"] = f"Rozpoczynanie pobierania dla {len(final_items)} artykułów..."
        BATCH_IMAGE_STATE["status_key"] = "batchStarting"
        BATCH_IMAGE_STATE["status_params"] = {"n": len(final_items)}
        BATCH_IMAGE_STATE["start_time"] = datetime.now().isoformat()
        BATCH_IMAGE_STATE["end_time"] = None
        BATCH_IMAGE_STATE["recent_results"] = []

    t = threading.Thread(target=_batch_download_worker, args=(final_items, delay_sec), daemon=True)
    t.start()

    return True, zsmsg("started", lang, n=len(final_items))


# ═══════════════════════════════════════════════════════════════════
# INDEKSOWANIE SCHEMATÓW PDF Z ZUKEN E3
# ═══════════════════════════════════════════════════════════════════

def _apply_active_schematic(cur, ps_code):
    """
    Ustawia is_active wśród schematów E3 projektu: plik wskazany przez użytkownika
    (zuken_controller_settings.main_schematic, po nazwie) albo najnowsza rewizja.
    """
    cur.execute("""
        SELECT id, filename FROM zuken_pdf_schematics
        WHERE UPPER(TRIM(ps_code)) = ? AND COALESCE(doc_kind, 'schematic') = 'schematic'
        ORDER BY revision_date DESC, id DESC;
    """, (ps_code,))
    rows = cur.fetchall()
    if not rows:
        return
    pick = rows[0][0]
    try:
        cur.execute("SELECT main_schematic FROM zuken_controller_settings WHERE ps_code = ?", (ps_code,))
        row = cur.fetchone()
        main = os.path.basename((row[0] if row else "") or "").lower()
    except sqlite3.OperationalError:
        main = ""
    if main:
        for r in rows:
            if (r[1] or "").lower() == main:
                pick = r[0]
                break
    cur.execute("UPDATE zuken_pdf_schematics SET is_active = 0 WHERE UPPER(TRIM(ps_code)) = ? AND COALESCE(doc_kind, 'schematic') = 'schematic'", (ps_code,))
    cur.execute("UPDATE zuken_pdf_schematics SET is_active = 1 WHERE id = ?", (pick,))


def index_zuken_pdf(filepath, ps_code=None, doc_kind="schematic", category="", lang="pl"):
    """
    Indeksuje wektorowy plik PDF ze schematem wyeksportowanym z Zuken E3.
    Wyciąga spisy arkuszy, numery stron oraz symbole aparatów i przewodów.
    doc_kind='manual' oznacza dokumentację urządzenia (instrukcje, schematy
    podzespołów) — indeksowaną i przeszukiwaną tak samo, ale wyłączoną
    z logiki rewizji is_active (nie dezaktywuje głównego schematu projektu).
    Zwraca (schematic_id, total_symbols, message).
    """
    if pypdf is None:
        return None, 0, "Biblioteka pypdf nie jest zainstalowana."

    if not os.path.exists(filepath):
        return None, 0, zsmsg("fileMissing", lang, v=filepath)

    filename = os.path.basename(filepath)
    file_size = os.path.getsize(filepath)
    file_mtime = os.path.getmtime(filepath)

    conn = get_db()
    cur = conn.cursor()

    # Sprawdź czy plik był już zaindeksowany i nie uległ modyfikacji
    cur.execute("""
        SELECT id, total_pages, filepath, ps_code, COALESCE(doc_kind, 'schematic') AS doc_kind,
               COALESCE(category, '') AS category
        FROM zuken_pdf_schematics
        WHERE (filepath = ? OR filename = ?) AND file_size = ? AND abs(file_mtime - ?) < 1 ORDER BY id
    """, (_kb_rel(filepath), filename, file_size, file_mtime))
    cached = cur.fetchone()
    if cached:
        # Treść bez zmian — nie indeksujemy ponownie, ale odświeżamy metadane
        # (typ, kategoria, ścieżka, PS), gdy plik przeniesiono lub zmieniła się klasyfikacja.
        new_ps = cached["ps_code"]
        if ps_code:
            new_ps = ps_code
        elif category == KB_COMPONENTS_DIR:
            new_ps = ""
        if (_kb_abs(cached["filepath"]), cached["doc_kind"], cached["category"], cached["ps_code"]) != (os.path.normpath(filepath), doc_kind, category or "", new_ps):
            # dokumentacja (nie-schemat) nie podlega logice rewizji — zawsze aktywna
            cur.execute("""UPDATE zuken_pdf_schematics SET filepath = ?, doc_kind = ?, category = ?, ps_code = ?,
                           is_active = CASE WHEN ? = 'schematic' THEN is_active ELSE 1 END WHERE id = ?;""",
                        (_kb_rel(filepath), doc_kind, category or "", new_ps, doc_kind, cached["id"]))
            conn.commit()
        conn.close()
        return cached["id"], 0, zsmsg("alreadyIndexed", lang, v=filename)

    # Jeśli podano lub wykryto z katalogu nadrzędnego PS code
    if not ps_code:
        parent_dir = os.path.basename(os.path.dirname(filepath))
        if re.match(r"^PS\d+", parent_dir, re.I):
            ps_code = parent_dir.upper()

    info = extract_project_info_from_filename(filename, [])
    if ps_code:
        info["ps_codes"] = ps_code

    try:
        reader = pypdf.PdfReader(filepath)
        total_pages = len(reader.pages)
    except Exception as e:
        conn.close()
        return None, 0, zsmsg("pdfReadErr", lang, f=filename, e=e)

    # Wyciągnij strukturę zakładek
    outline_map = {}
    def extract_outlines(items):
        for it in items:
            if isinstance(it, list):
                extract_outlines(it)
            else:
                title = getattr(it, "title", "")
                try:
                    p_idx = reader.get_destination_page_number(it)
                    outline_map[p_idx] = title
                except Exception:
                    pass
    try:
        if reader.outline:
            extract_outlines(reader.outline)
    except Exception:
        pass

    # Usuń stary wpis jeśli był o tej samej nazwie pliku
    cur.execute("DELETE FROM zuken_pdf_schematics WHERE filepath = ? OR filename = ?", (_kb_rel(filepath), filename))

    now_iso = datetime.now().isoformat()
    cur.execute("""
        INSERT INTO zuken_pdf_schematics (
            filename, filepath, project_name, ps_code, revision_date, revision_name,
            total_pages, file_size, file_mtime, is_active, indexed_at, doc_kind, category
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
    """, (
        filename, _kb_rel(filepath), info["project_name"], info["ps_codes"],
        info["revision_date"], info["revision_name"],
        total_pages, file_size, file_mtime, 1, now_iso, doc_kind, category or ""
    ))
    schematic_id = cur.lastrowid

    total_symbols_count = 0
    symbols_to_insert = []
    
    # Przejdź stronę po stronie
    for idx, page in enumerate(reader.pages):
        page_num = idx + 1
        raw_text = page.extract_text() or ""
        bookmark = outline_map.get(idx, "")

        sheet_num = str(page_num)
        sheet_title = f"Arkusz {page_num}"
        section_code = ""

        if bookmark:
            parts = [p.strip() for p in bookmark.split("|") if p.strip()]
            if parts:
                sheet_num = parts[0]
                if len(parts) > 1:
                    sheet_title = " | ".join(parts[1:])
                else:
                    sheet_title = parts[0]
            m_sec = re.search(r"(=[A-Za-z0-9_]+|\+[A-Za-z0-9_]+)", bookmark)
            if m_sec:
                section_code = m_sec.group(1)

        # Wstaw arkusz
        cur.execute("""
            INSERT INTO zuken_pdf_sheets (schematic_id, page_number, sheet_number, sheet_title, section_code, raw_text)
            VALUES (?, ?, ?, ?, ?, ?);
        """, (schematic_id, page_num, sheet_num, sheet_title, section_code, raw_text))
        sheet_id = cur.lastrowid

        # Ekstrakcja symboli z tekstu strony
        seen_on_page = set()

        devs = re.findall(r"(?:\b|\s)(-[A-Za-z0-9_]+)\b", raw_text)
        full_devs = re.findall(r"((?:=[A-Za-z0-9_]+)?(?:\+[A-Za-z0-9_]+)?-[A-Za-z0-9_]+)", raw_text)
        wire_matches = re.findall(r"\b([0-9]{1,4}[A-Za-z]{0,2}(?:_[0-9A-Za-z]+)?)\b", raw_text)

        for d in devs + full_devs:
            d = d.strip()
            if not d or len(d) < 2 or d in seen_on_page:
                continue
            if d.startswith("-") and d[1:].isdigit() and len(d[1:]) < 2:
                continue
            seen_on_page.add(d)

            sym_clean = re.sub(r"^[=+\-:]+", "", d)
            sym_type = "device"
            if d.startswith("-X") or "-X" in d:
                sym_type = "connector"
            elif d.startswith("-F") or "-F" in d:
                sym_type = "fuse"
            elif d.startswith("-RT") or "-RT" in d or d.startswith("-K") or "-K" in d:
                sym_type = "relay"
            elif d.startswith("-S") or "-S" in d:
                sym_type = "switch"
            elif d.startswith("-A") or "-A" in d:
                sym_type = "module"
            elif d.startswith("-SP") or "-SP" in d:
                sym_type = "splice"

            symbols_to_insert.append((schematic_id, sheet_id, page_num, sym_type, d, sym_clean, ""))

        for w in wire_matches:
            w = w.strip()
            if not w or len(w) < 2 or w in seen_on_page:
                continue
            if w in ["2025", "2026", "2024", "87654321", "12345678", "00", "01"]:
                continue
            seen_on_page.add(w)
            symbols_to_insert.append((schematic_id, sheet_id, page_num, "wire_signal", w, w, ""))

    if symbols_to_insert:
        cur.executemany("""
            INSERT INTO zuken_pdf_symbols (schematic_id, sheet_id, page_number, symbol_type, symbol_name, symbol_clean, context_info)
            VALUES (?, ?, ?, ?, ?, ?, ?);
        """, symbols_to_insert)
        total_symbols_count = len(symbols_to_insert)

    # Ustal status is_active: dla danego projektu / PS najnowsza rewizja ma is_active = 1,
    # starsze mają is_active = 0. Dotyczy wyłącznie schematów E3 (doc_kind='schematic') —
    # instrukcje i dokumenty projektu są zawsze aktywne i nie wpływają na rewizje.
    ps_val = info["ps_codes"]
    if ps_val and doc_kind == "schematic":
        _apply_active_schematic(cur, ps_val)

    conn.commit()
    conn.close()
    return schematic_id, total_symbols_count, zsmsg("indexedPdf", lang, p=total_pages, s=total_symbols_count)


def get_pdf_schematics():
    """Zwraca listę zaindeksowanych schematów PDF z informacją o rewizjach."""
    init_zuken_tables()
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT id, filename, filepath, project_name, ps_code, revision_date, revision_name,
               total_pages, is_active, indexed_at, COALESCE(doc_kind, 'schematic') AS doc_kind, category
        FROM zuken_pdf_schematics
        ORDER BY is_active DESC, revision_date DESC, id DESC;
    """)
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


def find_zuken_executable():
    """Wyszukuje ścieżkę do Zuken E3.series (E3.series.exe) w rejestrze Windows lub typowych folderach."""
    if os.name != "nt":
        return None
    try:
        import winreg
        # 1. Sprawdź HKCR\E3S\shell\open\command
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"E3S\shell\open\command") as k:
                val = winreg.QueryValue(k, None)
                if val:
                    m = re.search(r'"([^"]+\.exe)"', val, re.I) or re.search(r'([^\s]+\.exe)', val, re.I)
                    if m and os.path.exists(m.group(1)):
                        return m.group(1)
        except Exception:
            pass

        # 2. Sprawdź App Paths
        for key_path in [
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\E3.series.exe",
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\E3.series.exe",
        ]:
            for root in [winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER]:
                try:
                    with winreg.OpenKey(root, key_path) as k:
                        val = winreg.QueryValue(k, None)
                        if val and os.path.exists(val):
                            return val
                except Exception:
                    pass

        # 3. Sprawdź wpisy deinstalatora
        for uninstall_key in [
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
        ]:
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, uninstall_key) as k_un:
                    for i in range(winreg.QueryInfoKey(k_un)[0]):
                        try:
                            subkey_name = winreg.EnumKey(k_un, i)
                            with winreg.OpenKey(k_un, subkey_name) as subk:
                                disp, _ = winreg.QueryValueEx(subk, "DisplayName")
                                if "zuken" in str(disp).lower() or "e3.series" in str(disp).lower():
                                    try:
                                        loc, _ = winreg.QueryValueEx(subk, "InstallLocation")
                                        if loc:
                                            cand = os.path.join(loc, "E3.series.exe")
                                            if os.path.exists(cand):
                                                return cand
                                    except Exception:
                                        pass
                        except Exception:
                            continue
            except Exception:
                pass
    except Exception:
        pass

    # 4. Sprawdź typowe foldery instalacyjne
    import glob
    candidates = [
        r"C:\Program Files\Zuken\E3.series_2027\E3.series.exe",
        r"C:\Program Files\Zuken\E3.series_2026\E3.series.exe",
        r"C:\Program Files\Zuken\E3.series_2025\E3.series.exe",
        r"C:\Program Files\Zuken\E3.series_2024\E3.series.exe",
    ]
    candidates.extend(glob.glob(r"C:\Program Files\Zuken\E3.series_*\E3.series.exe"))
    candidates.extend(glob.glob(r"C:\Program Files (x86)\Zuken\E3.series_*\E3.series.exe"))
    for p in candidates:
        if os.path.exists(p):
            return p
    return None


def resolve_kb_filepath(filepath, heal_db=False):
    """
    Mapuje zapisaną w bazie ścieżkę pliku Bazy wiedzy na lokalną lokalizację.
    Ścieżki w DB są absolutne i zależne od maszyny, na której indeksowano —
    po skopiowaniu aplikacji na inny komputer stare ścieżki nie istnieją.
    Obcina część ścieżki po „Baza wiedzy\\" i dokleja do lokalnego
    BAZA_WIEDZY_DIR; przy heal_db=True zapisuje naprawioną ścieżkę w DB.
    """
    if not filepath:
        return filepath
    if os.path.exists(filepath):
        return filepath
    if not os.path.isabs(filepath):
        # Zapisana ścieżka względna (względem BAZA_WIEDZY_DIR)
        cand = os.path.normpath(os.path.join(BAZA_WIEDZY_DIR, filepath))
        if os.path.exists(cand):
            return cand

    norm = filepath.replace("/", "\\")
    marker = "baza wiedzy\\"
    i = norm.lower().rfind(marker)
    if i >= 0:
        # Ścieżki w DB mogą pochodzić z Windows (backslashe) — na Linuxie
        # trzeba je przekonwertować na os.sep, inaczej exists() pada.
        rel = norm[i + len(marker):].replace("\\", os.sep)
        cand = os.path.normpath(os.path.join(BAZA_WIEDZY_DIR, rel))
        if os.path.exists(cand):
            if heal_db:
                try:
                    c = get_db()
                    c.execute("UPDATE zuken_pdf_schematics SET filepath = ? WHERE filepath = ?;",
                              (_kb_rel(cand), filepath))
                    c.commit()
                    c.close()
                except Exception:
                    pass
            return cand

    # Ostateczność: szukaj po samej nazwie pliku w całej Bazie wiedzy
    # (basename() na POSIX nie rozumie backslashy — najpierw konwersja na '/').
    fname = os.path.basename(filepath.replace("\\", "/"))
    if fname and os.path.isdir(BAZA_WIEDZY_DIR):
        try:
            for hit in Path(BAZA_WIEDZY_DIR).glob(f"**/{fname}"):
                if os.path.isfile(hit):
                    if heal_db:
                        try:
                            c = get_db()
                            c.execute("UPDATE zuken_pdf_schematics SET filepath = ? WHERE filepath = ?;",
                                      (_kb_rel(str(hit)), filepath))
                            c.commit()
                            c.close()
                        except Exception:
                            pass
                    return str(hit)
        except Exception:
            pass
    return filepath


def find_sumatra_executable():
    """Wyszukuje ścieżkę do programu SumatraPDF.exe (najpierw w katalogu aplikacji, potem w systemie)."""
    # 1. Główny priorytet: SumatraPDF wgrana do katalogu programu rejestru usterek
    local_sumatra = os.path.join(STATIC_DIR, "SumatraPDF.exe")
    if os.path.exists(local_sumatra):
        return local_sumatra

    cwd_sumatra = os.path.join(os.getcwd(), "SumatraPDF.exe")
    if os.path.exists(cwd_sumatra):
        return cwd_sumatra

    if os.name != "nt":
        return None

    try:
        import winreg
        for key_path in [
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\SumatraPDF.exe",
        ]:
            for root in [winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER]:
                try:
                    with winreg.OpenKey(root, key_path) as k:
                        val = winreg.QueryValue(k, None)
                        if val and os.path.exists(val):
                            return val
                except Exception:
                    pass
    except Exception:
        pass

    common_paths = [
        r"C:\Program Files\SumatraPDF\SumatraPDF.exe",
        r"C:\Program Files (x86)\SumatraPDF\SumatraPDF.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\SumatraPDF\SumatraPDF.exe"),
    ]
    for p in common_paths:
        if os.path.exists(p):
            return p
    return None


def find_acrobat_executable():
    """Wyszukuje ścieżkę do Adobe Acrobat / Acrobat Reader w rejestrze Windows lub typowych folderach."""
    if os.name != "nt":
        return None
    try:
        import winreg
        for key_path in [
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\Acrobat.exe",
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\AcroRd32.exe",
        ]:
            for root in [winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER]:
                try:
                    with winreg.OpenKey(root, key_path) as k:
                        val = winreg.QueryValue(k, None)
                        if val and os.path.exists(val):
                            return val
                except Exception:
                    pass
    except Exception:
        pass

    common_paths = [
        r"C:\Program Files\Adobe\Acrobat DC\Acrobat\Acrobat.exe",
        r"C:\Program Files\Adobe\Acrobat Reader DC\Reader\AcroRd32.exe",
        r"C:\Program Files (x86)\Adobe\Acrobat Reader DC\Reader\AcroRd32.exe",
        r"C:\Program Files\Adobe\Acrobat 2020\Acrobat\Acrobat.exe",
        r"C:\Program Files (x86)\Adobe\Acrobat 2020\Acrobat\Acrobat.exe",
    ]
    for p in common_paths:
        if os.path.exists(p):
            return p
    return None


def find_e3s_counterpart(pdf_filepath):
    """
    Dla wskazanego pliku PDF wyszukuje odpowiadający mu plik projektu Zuken (.e3s).
    Szuka najpierw pliku o tej samej nazwie w tym samym folderze,
    następnie pasującego pliku w podkatalogu projektu lub Bazie wiedzy.
    """
    if not pdf_filepath:
        return None

    # 1. Ten sam katalog i ten sam rdzeń nazwy z rozszerzeniem .e3s
    p = Path(pdf_filepath)
    direct_e3s = p.with_suffix(".e3s")
    if direct_e3s.exists():
        return str(direct_e3s)

    parent_dir = p.parent
    if parent_dir.exists():
        # 2. Inny plik .e3s w tym samym katalogu
        e3s_in_dir = list(parent_dir.glob("*.e3s"))
        if len(e3s_in_dir) == 1:
            return str(e3s_in_dir[0])
        elif len(e3s_in_dir) > 1:
            # Dopasuj najbardziej zbliżoną nazwę
            stem_clean = re.sub(r"[_\-\s]+", "", p.stem).lower()
            for cand in e3s_in_dir:
                cand_clean = re.sub(r"[_\-\s]+", "", cand.stem).lower()
                if cand_clean == stem_clean or cand_clean in stem_clean or stem_clean in cand_clean:
                    return str(cand)
            return str(e3s_in_dir[0])

    # 3. Szukanie w Bazie wiedzy
    fname_stem = p.stem
    kb_path = Path(BAZA_WIEDZY_DIR)
    if kb_path.exists():
        matches = list(kb_path.glob(f"**/{fname_stem}.e3s"))
        if matches and matches[0].exists():
            return str(matches[0])

    return None


def detect_zuken_edition():
    """
    Automatycznie rozpoznaje czy na danej stacji roboczej zainstalowano pełną wersję projektancką
    (Zuken E3.series Designer/Editor), czy wersję przeglądarki (E3.view).

    Sprawdza:
    1. Rejestr Windows (domyślne powiązanie HKCR\\E3S\\shell\\open\\command):
       - obecność przełącznika /view oznacza wersję Viewer
       - brak /view oznacza pełną wersję Designer
    2. Plik licencji wskazany w ZUKEN_LICENSE_FILE lub w folderze Zuken:
       - cechy E3schematic, E3cable, E3enterprise, E3designer -> pełna wersja Designer
       - tylko E3view -> Viewer
    Zwraca krotkę: (is_viewer: bool, mode_label: str)
    """
    if os.name != "nt":
        return True, "Zuken E3.view (Viewer)"

    # 1. Sprawdź powiązanie powłoki w rejestrze Windows
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"E3S\shell\open\command") as k:
            cmd = (winreg.QueryValue(k, None) or "").lower()
            if cmd:
                if "/view" in cmd:
                    return True, "Zuken E3.view (Viewer)"
                else:
                    return False, "Zuken E3.series (Designer)"
    except Exception:
        pass

    # 2. Sprawdź cechy pliku licencji
    try:
        lic_paths = []
        env_lic = os.environ.get("ZUKEN_LICENSE_FILE")
        if env_lic:
            lic_paths.append(env_lic)

        for p in [
            r"C:\Program Files\Zuken\E3.series_2027\license.dat",
            r"C:\Program Files\Zuken\E3.series_2027\licence.dat",
            r"C:\Program Files\Zuken\license.dat",
            r"C:\Program Files\Zuken\licence.dat",
        ]:
            if p not in lic_paths:
                lic_paths.append(p)

        for lp in lic_paths:
            if os.path.exists(lp):
                with open(lp, "r", errors="ignore") as f:
                    content = f.read()
                if re.search(r"FEATURE\s+(E3schematic|E3cable|E3enterprise|E3series|E3designer)", content, re.I):
                    return False, "Zuken E3.series (Designer)"
                if re.search(r"FEATURE\s+E3view", content, re.I):
                    return True, "Zuken E3.view (Viewer)"
    except Exception:
        pass

    # Domyślnie, jeśli nie udało się precyzyjnie ustalić
    return True, "Zuken E3.view (Viewer)"


def open_in_zuken(e3s_filepath, sheet_number=None, sheet_title=None, lang="pl"):
    """
    Otwiera projekt .e3s w programie Zuken E3.
    Automatycznie dostosowuje tryb do stanowiska:
    - Projektant (pełna licencja): uruchamia pełny Zuken E3.series (Designer)
    - Przeglądarka (warsztat/serwis): uruchamia w trybie Zuken E3.view z licencją viewer
    """
    if not os.path.exists(e3s_filepath):
        return False, zsmsg("e3sMissing", lang, v=e3s_filepath)

    is_viewer, mode_label = detect_zuken_edition()

    sheet_info = zsmsg("sheetN", lang, n=sheet_number) if sheet_number else zsmsg("sheetIndicated", lang)
    if sheet_title:
        sheet_info += f" ({sheet_title})"

    # 1. Metoda główna: Systemowe powiązanie Windows dla plików .e3s (os.startfile)
    # Na komputerze projektanta Windows domyślnie uruchamia pełnego Designera.
    # Na komputerze z licencją przeglądarki Windows domyślnie uruchamia E3.view.
    try:
        if hasattr(os, "startfile"):
            os.startfile(e3s_filepath)
            return True, zsmsg("openedInMode", lang, m=mode_label, s=sheet_info)
    except Exception:
        pass

    # 2. Bezpośrednie wywołanie E3.series.exe z odpowiednimi flagami
    zuken_exe = find_zuken_executable()
    if zuken_exe and os.path.exists(zuken_exe):
        try:
            import ctypes
            # Dla Viewera konieczne /view /plus; dla pełnego Designera /plus (bez /view)
            args = f'/view /plus "{e3s_filepath}"' if is_viewer else f'/plus "{e3s_filepath}"'
            ret = ctypes.windll.shell32.ShellExecuteW(None, "open", zuken_exe, args, None, 1)
            if ret > 32:
                return True, zsmsg("openedInMode", lang, m=mode_label, s=sheet_info)
        except Exception:
            pass

        try:
            import subprocess
            flags = 0x00000008 | 0x00000200 # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
            cmd_args = [zuken_exe, "/view", "/plus", e3s_filepath] if is_viewer else [zuken_exe, "/plus", e3s_filepath]
            subprocess.Popen(cmd_args, creationflags=flags)
            return True, zsmsg("openedInMode", lang, m=mode_label, s=sheet_info)
        except Exception as e:
            return False, zsmsg("launchErr", lang, m=mode_label, e=e)

    return False, zsmsg("launchFail", lang, m=mode_label)


def open_in_sumatra(pdf_filepath, page_number=1, lang="pl"):
    """Otwiera plik PDF w programie SumatraPDF na określonej stronie."""
    sumatra_exe = find_sumatra_executable()
    if not sumatra_exe or not os.path.exists(sumatra_exe):
        return False, zsmsg("noSumatra", lang)

    if not os.path.exists(pdf_filepath):
        return False, zsmsg("fileMissing", lang, v=pdf_filepath)

    page_arg = int(page_number) if page_number and int(page_number) > 0 else 1

    try:
        import ctypes
        args = f'-reuse-instance -page {page_arg} "{pdf_filepath}"'
        ret = ctypes.windll.shell32.ShellExecuteW(None, "open", sumatra_exe, args, None, 1)
        if ret > 32:
            return True, zsmsg("openedSumatra", lang, n=page_arg)
    except Exception:
        pass

    try:
        import subprocess
        flags = 0x00000008 | 0x00000200
        subprocess.Popen([sumatra_exe, "-reuse-instance", "-page", str(page_arg), pdf_filepath], creationflags=flags)
        return True, zsmsg("openedSumatra", lang, n=page_arg)
    except Exception as e:
        return False, zsmsg("sumatraErr", lang, e=e)


def open_schematic_in_system(filepath, page_number=1, sheet_number=None, sheet_title=None, lang="pl"):
    """
    Inteligentne otwieranie schematu z zachowaniem priorytetów:
    1. Zuken E3.series (jeśli program jest zainstalowany i istnieje plik .e3s)
    2. SumatraPDF na wskazanym numerze strony (z katalogu programu)
    3. Adobe Acrobat (jeśli zainstalowany)
    4. Domyślny program PDF systemu Windows
    """
    # 1. Sprawdź czy plik istnieje pod wskazaną ścieżką; jeśli nie, poszukaj go w Bazie wiedzy
    if not os.path.exists(filepath):
        fname = os.path.basename(filepath)
        candidates = list(Path(BAZA_WIEDZY_DIR).glob(f"**/{fname}"))
        if candidates and candidates[0].exists():
            filepath = str(candidates[0])
            try:
                conn_up = get_db()
                conn_up.execute("UPDATE zuken_pdf_schematics SET filepath = ? WHERE filename = ?", (_kb_rel(filepath), fname))
                conn_up.commit()
                conn_up.close()
            except Exception:
                pass
        else:
            return False, zsmsg("fileMissing", lang, v=filepath)

    # PRIORYTET 1: Zuken E3.series + plik .e3s
    zuken_exe = find_zuken_executable()
    if zuken_exe:
        e3s_file = find_e3s_counterpart(filepath)
        if e3s_file and os.path.exists(e3s_file):
            ok, msg = open_in_zuken(e3s_file, sheet_number=sheet_number, sheet_title=sheet_title, lang=lang)
            if ok:
                return True, msg

    # PRIORYTET 2: SumatraPDF na wskazanym arkuszu
    sumatra_exe = find_sumatra_executable()
    if sumatra_exe:
        ok, msg = open_in_sumatra(filepath, page_number=page_number, lang=lang)
        if ok:
            return True, msg

    # PRIORYTET 3: Adobe Acrobat
    acro = find_acrobat_executable()
    if acro and os.path.exists(acro):
        try:
            import ctypes
            args = f'/A "page={page_number}" "{filepath}"' if page_number and int(page_number) > 0 else f'"{filepath}"'
            ret = ctypes.windll.shell32.ShellExecuteW(None, "open", acro, args, None, 1)
            if ret > 32:
                return True, zsmsg("openedAcrobat", lang, n=page_number)
        except Exception:
            pass

        try:
            import subprocess
            flags = 0x00000008 | 0x00000200
            if page_number and int(page_number) > 0:
                subprocess.Popen([acro, "/A", f"page={page_number}", filepath], creationflags=flags)
            else:
                subprocess.Popen([acro, filepath], creationflags=flags)
            return True, zsmsg("openedAcrobat", lang, n=page_number)
        except Exception:
            pass

    # PRIORYTET 4: Domyślna aplikacja systemowa Windows
    try:
        if hasattr(os, "startfile"):
            os.startfile(filepath)
            return True, zsmsg("openedDefault", lang)
        else:
            import subprocess
            subprocess.Popen(["xdg-open", filepath])
            return True, zsmsg("openedBrowser", lang)
    except Exception as e:
        return False, str(e)


def open_pdf_in_system(filepath, page_number=1, lang="pl"):
    """
    Otwiera plik PDF w natywnej aplikacji Windows (SumatraPDF na wskazanym arkuszu,
    Adobe Acrobat lub programie domyślnym).
    """
    # 1. SumatraPDF
    sumatra_exe = find_sumatra_executable()
    if sumatra_exe:
        ok, msg = open_in_sumatra(filepath, page_number=page_number, lang=lang)
        if ok:
            return True, msg

    # 2. Adobe Acrobat
    acro = find_acrobat_executable()
    if acro and os.path.exists(acro):
        try:
            import ctypes
            args = f'/A "page={page_number}" "{filepath}"' if page_number and int(page_number) > 0 else f'"{filepath}"'
            ret = ctypes.windll.shell32.ShellExecuteW(None, "open", acro, args, None, 1)
            if ret > 32:
                return True, zsmsg("openedAcrobat", lang, n=page_number)
        except Exception:
            pass
        try:
            import subprocess
            flags = 0x00000008 | 0x00000200
            if page_number and int(page_number) > 0:
                subprocess.Popen([acro, "/A", f"page={page_number}", filepath], creationflags=flags)
            else:
                subprocess.Popen([acro, filepath], creationflags=flags)
            return True, zsmsg("openedAcrobat", lang, n=page_number)
        except Exception:
            pass

    # 3. Domyślne skojarzenie Windows
    try:
        if hasattr(os, "startfile"):
            os.startfile(filepath)
            return True, zsmsg("openedDefault", lang)
        else:
            import subprocess
            subprocess.Popen(["xdg-open", filepath])
            return True, zsmsg("openedBrowser", lang)
    except Exception as e:
        return False, str(e)


# Słownik synonimów dla wyszukiwania w arkuszach PDF
PDF_SYNONYMS = {
    "DRZWI": ["DOOR", "CAB DOORS", "DPR", "DPL", "CENTRAL LOCKING"],
    "DOOR": ["CAB DOORS", "DOOR", "CENTRAL LOCKING"],
    "PRZESUW": ["DOOR", "DPR", "CENTRAL LOCKING"],
    "ZAMEK": ["CENTRAL LOCKING", "LOCK"],
    "RYGIEL": ["CENTRAL LOCKING", "LOCK"],
    "LOCK": ["CENTRAL LOCKING", "LOCK"],
    "CENTRALNY": ["CENTRAL LOCKING"],
    "12V": ["12V", "12V SUPPLY", "SOCKET", "OUTLETS"],
    "110V": ["110V", "110V SUPPLY", "110V FUSE"],
    "GNIAZDO": ["OUTLETS", "SOCKET"],
    "OUTLETS": ["OUTLETS", "SOCKET"],
    "WENTYLATOR": ["HVAC", "FAN"],
    "KLIMATYZACJA": ["HVAC"],
    "HVAC": ["HVAC", "FAN"],
    "SYRENA": ["SIREN"],
    "SIREN": ["SIREN"],
    "OŚWIETLENIE": ["LIGHT", "SCENE LIGHT", "INNER LIGHT", "BLUES"],
    "OSWIETLENIE": ["LIGHT", "SCENE LIGHT", "INNER LIGHT", "BLUES"],
    "ŚWIATŁA": ["LIGHT", "BLUES", "CENTRAL LOCKING", "WARNING", "STEP LIGHT"],
    "SWIATLA": ["LIGHT", "BLUES", "CENTRAL LOCKING", "WARNING", "STEP LIGHT"],
    "BLUES": ["BLUES", "BODY BLUES", "REAR BLUES", "FRONT BLUES"],
    "NIEBIESKIE": ["BLUES", "FRONT BLUES", "BODY BLUES"],
    "ANTYKOLIZYJNE": ["CENTRAL LOCKING", "DOOR", "DIODE", "X245", "X246", "X248", "BLUES", "WARNING", "LIGHT", "STEP LIGHT"],
    "ANTYKOLIZYJNA": ["CENTRAL LOCKING", "DOOR", "DIODE", "X245", "X246", "X248", "BLUES", "WARNING", "LIGHT", "STEP LIGHT"],
    "ANTYKOLIZYJNYCH": ["CENTRAL LOCKING", "DOOR", "DIODE", "X245", "X246", "X248", "BLUES", "WARNING", "LIGHT", "STEP LIGHT"],
    "KOLIZYJNE": ["CENTRAL LOCKING", "DOOR", "BLUES", "WARNING"],
    "KRAŃCÓWKA": ["DOOR SWITCH", "SWITCH", "DOOR", "CENTRAL LOCKING"],
    "KRANCOWKA": ["DOOR SWITCH", "SWITCH", "DOOR", "CENTRAL LOCKING"],
    "KRAŃCÓWKI": ["DOOR SWITCH", "SWITCH", "DOOR", "CENTRAL LOCKING"],
    "KRANCOWKI": ["DOOR SWITCH", "SWITCH", "DOOR", "CENTRAL LOCKING"],
    "DIODA": ["DIODE", "X245", "X246", "X248"],
    "DIODY": ["DIODE", "X245", "X246", "X248"],
    "OSTRZEGAWCZE": ["WARNING", "BLUES", "BEACON", "LIGHT"],
    "STOPNIA": ["STEP LIGHT", "CENTRAL LOCKING"],
    "STOPNIE": ["STEP LIGHT", "CENTRAL LOCKING"],
    "SCHOWKA": ["LOCKER LIGHT"],
    "SCHOWEK": ["LOCKER LIGHT"],
    "RADIO": ["ENTERTAIMENT RADIO", "RADIO", "SPEAKER LEFT", "SPEAKER RIGHT", "X239", "X240", "X238", "X305", "QC5", "QC6", "QC7", "QC8", "304", "305", "306"],
    "RADIA": ["ENTERTAIMENT RADIO", "RADIO", "SPEAKER LEFT", "SPEAKER RIGHT", "X239", "X240", "X238", "X305", "QC5", "QC6", "QC7", "QC8", "304", "305", "306"],
    "INTERCOM": ["INTERCOM", "MID", "X45", "X49", "X39", "X40", "A101", "SPEAKER INTERCOM", "O1.14"],
    "INTERKOM": ["INTERCOM", "MID", "X45", "X49", "X39", "X40", "A101", "SPEAKER INTERCOM", "O1.14"],
    "DOMOFON": ["INTERCOM", "MID", "X45", "X49", "X39", "X40", "A101", "SPEAKER INTERCOM"],
    "GŁOŚNIK": ["SPEAKERS", "SPEAKER", "LAUTSPRECHER"],
    "GLOSNIK": ["SPEAKERS", "SPEAKER", "LAUTSPRECHER"],
    "GŁOŚNIKA": ["SPEAKERS", "SPEAKER", "LAUTSPRECHER"],
    "GLOSNIKA": ["SPEAKERS", "SPEAKER", "LAUTSPRECHER"],
    "GŁOŚNIKI": ["SPEAKERS", "SPEAKER", "LAUTSPRECHER"],
    "GLOSNIKI": ["SPEAKERS", "SPEAKER", "LAUTSPRECHER"],
    "SPEAKER": ["SPEAKERS", "SPEAKER", "LAUTSPRECHER"],
    "SPEAKERS": ["SPEAKERS", "SPEAKER", "LAUTSPRECHER"],
    "LAUTSPRECHER": ["SPEAKERS", "SPEAKER"],
    "LT": ["LT", "LT-CAB", "LT CAB +", "LT CAB -", "LT SALOON"],
    "AUDIO": ["SPEAKERS", "SPEAKER", "RADIO", "INTERCOM"],
    "DŹWIĘK": ["SPEAKERS", "SPEAKER", "SIREN", "REVERSE ALARM", "LT"],
    "DZWIĘK": ["SPEAKERS", "SPEAKER", "SIREN", "REVERSE ALARM", "LT"],
    "TRENNWAND": ["BOX-CAB INTERFACE", "CAB", "TWM", "TWL", "TWR", "X292", "X296", "X10"],
    "GRODZIOWA": ["BOX-CAB INTERFACE", "CAB", "TWM", "TWL", "TWR", "X292", "X296", "X10"],
    "ŚCIANKA": ["BOX-CAB INTERFACE", "CAB", "TWM", "TWL", "TWR", "X292", "X296", "X10"],
    "BEZPIECZNIK": ["FUSE", "110V FUSE", "COMMS FUSE"],
    "FUSE": ["FUSE"],
    "PRZEKAŹNIK": ["RELAY"],
    "PRZEKAZNIK": ["RELAY"],
    "RELAY": ["RELAY"],
    "KFG": ["KFG"],
    "CARNATION": ["CARNATION", "A15", "SPEAKER CARNATION", "X244", "X258", "LT CAB", "LT SALOON"],
    "MDVS": ["MDVS"],
    "ORTUS": ["ORTUS"],
    "ECORUN": ["ECORUN", "ECO RUN INTERFACE"],
    "PANIC": ["PIR|PANIC", "PANIC"],
    "PIR": ["PIR|PANIC"],
    "COFANIA": ["REVERSE ALARM"],
    "REVERSE": ["REVERSE ALARM"],
    "KAMERA": ["MDVS", "RECORDER", "MONITOR", "CCTV"],
    "CZUJNIK": ["SENSOR", "EXTERNAL SENSOR", "HVAC"],
    "TEMPERATURA": ["HVAC", "EXTERNAL SENSOR", "HEATER"],
    "TEMPERATURY": ["HVAC", "EXTERNAL SENSOR", "HEATER"],
    "EBERSPACHER": ["HVAC", "HEATER", "47 =BOX"],
    "EBERSPÄCHER": ["HVAC", "HEATER", "47 =BOX"],
    "OBRYSOWE": ["MARKER LIGHT", "SIDELIGHT"],
    "OBRYSOWY": ["MARKER LIGHT", "SIDELIGHT"],
    "OBRYSÓWKA": ["MARKER LIGHT", "SIDELIGHT"],
    "OBRYSOWKA": ["MARKER LIGHT", "SIDELIGHT"],
    "MARKER": ["MARKER LIGHT", "SIDELIGHT"],
    "SIDELIGHT": ["MARKER LIGHT", "SIDELIGHT"],
    "SENSOR": ["EXTERNAL SENSOR", "HVAC"]
}

GENERIC_TERMS = {"12V", "230V", "110V", "115V", "24V", "12", "24", "110", "115", "230", "GND", "MASA", "CAN", "0V"}


def extract_query_phrases_and_tokens(query, extra_tokens=None):
    """
    Wyciąga frazy złożone (np. '12V SOCKET 3', 'MARKER LIGHT'), specyficzne słowa kluczowe oraz oddziela ogólne symbole napięć/mas.
    """
    q_raw = (query or "").strip()
    q_upper = q_raw.upper()

    compound_phrases = []
    specific_tokens = set()
    generic_tokens = set()

    # 1. Wzorce dla gniazd z numerem (np. "gniazdo 3/12V", "gniazdo 3", "socket 3", "3/12V", "12V socket 3")
    m_sock_num = re.search(r"(?:GNIAZDO|GNIAZDKO|SOCKET|OUTLET)\s*([0-9]+)(?:\s*[\/\-]\s*12V)?", q_upper)
    if m_sock_num:
        num = m_sock_num.group(1)
        compound_phrases.extend([f"12V SOCKET {num}", f"12 V SOCKET {num}", f"SOCKET {num}", f"OUTLET {num}"])
        specific_tokens.add(f"SOCKET {num}")
        specific_tokens.add("OUTLETS")
        specific_tokens.add("SOCKET")

    m_num_12v = re.search(r"\b([0-9]+)\s*[\/\-]\s*12V\b", q_upper)
    if m_num_12v:
        num = m_num_12v.group(1)
        compound_phrases.extend([f"12V SOCKET {num}", f"12 V SOCKET {num}", f"SOCKET {num}"])
        specific_tokens.add(f"SOCKET {num}")
        specific_tokens.add("OUTLETS")
        specific_tokens.add("SOCKET")

    # Wzorce dla fraz złożonych systemów audio, oświetlenia, czujników i złączy
    for p_phrase in [
        "MARKER LIGHT", "EXTERNAL SENSOR", "SIDELIGHT RH", "SIDELIGHT LH", "SIDELIGHT",
        "FRONT BLUES", "REAR BLUES", "CENTRAL LOCKING", "SPEAKER CARNATION",
        "IONV MAP LIGHT SPEAKERS", "MAP LIGHT", "BOX-CAB INTERFACE", "LT CAB", "LT SALOON"
    ]:
        if p_phrase in q_upper:
            if p_phrase not in compound_phrases:
                compound_phrases.append(p_phrase)
            specific_tokens.add(p_phrase)

    # Detekcja usterki głośników / audio: rozróżnienie Carnation vs Interkom vs Radio samochodowe
    is_carnation_intent = any(k in q_upper for k in ["CARNATION", "EVPSS", "KOMUNIKAT", "OSTRZEŻ", "OSTRZEZ"])
    is_intercom_intent = any(k in q_upper for k in ["INTERCOM", "INTERKOM", "DOMOFON", "WOLFELEC"])
    is_radio_intent = any(k in q_upper for k in ["RADIO", "RADIA", "RADIOW", "LEWY", "PRAWY", "LEFT", "RIGHT", "ENTERTAINMENT", "ENTERTAIMENT", "BALANS"])
    is_speaker_intent = any(k in q_upper for k in ["GŁOŚNIK", "GLOSNIK", "SPEAKER", "LAUTSPRECHER", "LT", "AUDIO"])

    if is_radio_intent:
        for sp_p in ["ENTERTAIMENT RADIO", "SPEAKER LEFT", "SPEAKER RIGHT", "RADIO VOLUME", "RADIO INTERFACE"]:
            if sp_p not in compound_phrases:
                compound_phrases.append(sp_p)
        specific_tokens.update(["ENTERTAIMENT RADIO", "SPEAKER LEFT", "SPEAKER RIGHT", "X239", "X240", "X238", "X305", "QC5", "QC6", "QC7", "QC8", "-304", "-305", "-306", "304", "305", "306", "HPL", "HPR"])
    elif is_intercom_intent:
        for sp_p in ["SPEAKER INTERCOM CAB", "SPEAKER INTERCOM BOX", "INTERCOM"]:
            if sp_p not in compound_phrases:
                compound_phrases.append(sp_p)
        specific_tokens.update(["INTERCOM", "X45", "X49", "X39", "X40", "X306", "A101", "-A101", "1612", "1613", "264", "267", "O1.14"])
    elif is_carnation_intent or is_speaker_intent:
        for sp_p in ["SPEAKER CARNATION", "IONV MAP LIGHT SPEAKERS", "LT CAB", "LT SALOON"]:
            if sp_p not in compound_phrases:
                compound_phrases.append(sp_p)
        specific_tokens.update(["SPEAKER CARNATION", "X244", "X258", "-X244", "-X258", "A15", "-A15", "LT CAB", "LT SALOON", "304_1", "472", "473"])

    # Detekcja ścianki grodziowej / przejść kabina-zabudowa
    if any(k in q_upper for k in ["TRENNWAND", "GRODZIOW", "ŚCIANK", "SCIAN"]):
        if "BOX-CAB INTERFACE" not in compound_phrases:
            compound_phrases.append("BOX-CAB INTERFACE")
        specific_tokens.update(["BOX-CAB INTERFACE", "TWM", "TWL", "TWR", "X296", "X292", "X10"])

    # Wzorce dla innych obwodów z numerami (np. X132, X179, X175, F18, RT127)
    for m_code in re.findall(r"\b([XFKM][0-9]{1,4}[A-Z]?|RT[0-9]{1,4}|SP[0-9]{1,4})\b", q_upper):
        specific_tokens.add(m_code)

    all_raw_tokens = re.findall(r"[A-Za-z0-9ĄĆĘŁŃÓŚŹŻ_\-\+]+", q_upper)
    if extra_tokens:
        for et in extra_tokens:
            all_raw_tokens.extend(re.findall(r"[A-Za-z0-9ĄĆĘŁŃÓŚŹŻ_\-\+]+", et.upper()))

    for t in all_raw_tokens:
        clean = re.sub(r"^[=+\-:]+", "", t)
        if t in GENERIC_TERMS or clean in GENERIC_TERMS:
            generic_tokens.add(t)
            if clean:
                generic_tokens.add(clean)
        elif len(t) >= 2:
            specific_tokens.add(t)
            if clean:
                specific_tokens.add(clean)
            for k, syns in PDF_SYNONYMS.items():
                if k in t or t in k:
                    for s in syns:
                        if s in GENERIC_TERMS:
                            generic_tokens.add(s)
                        else:
                            specific_tokens.add(s)

    has_specific = len(specific_tokens) > 0 or len(compound_phrases) > 0
    return compound_phrases, specific_tokens, generic_tokens, has_specific


def find_pdf_sheets_for_query(query, ps_code=None, limit=25, extra_tokens=None, explicit_sheet_numbers=None, circuit_devices=None, circuit_signals=None, primary_symbols=None, category=None, lang="pl"):
    """
    Przeszukuje zaindeksowane arkusze PDF z inteligentnym scoringiem relewancji:
    - Pełnotekstowe przeszukiwanie treści arkuszy PDF (raw_text) dla precyzyjnych fraz (np. '12V SOCKET 3', 'MARKER LIGHT').
    - Promowanie arkuszy tematycznych (np. 'OUTLETS', 'HVAC' dla zapytania o gniazda/klimatyzację).
    - Silne faworyzowanie kluczowych złączy podanych w wariancie lub zgłoszeniu (primary_symbols).
    - Powiązanie ze zidentyfikowanymi aparatami i złączami obwodu (np. X392).
    - Eliminacja szumu: arkusze pasujące jedynie do powszechnego '12V' są odrzucane, jeśli zapytanie dotyczyło konkretnej funkcji.
    - Oznaczanie głównego rekomendowanego arkusza flagą is_primary_match.
    """
    if not query and not extra_tokens and not explicit_sheet_numbers and not circuit_devices and not primary_symbols:
        return []

    compound_phrases, specific_tokens, generic_tokens, has_specific = extract_query_phrases_and_tokens(query, extra_tokens)

    conn = get_db()
    cur = conn.cursor()

    ps_filter = "AND (sch.ps_code = ? OR sch.ps_code LIKE ?)" if ps_code else ""
    ps_params = [ps_code, f"%{ps_code}%"] if ps_code else []

    cur.execute(f"""
        SELECT sh.id as sheet_id, sh.schematic_id, sh.page_number, sh.sheet_number, sh.sheet_title,
               sh.section_code, sh.raw_text, sch.filename, sch.project_name, sch.revision_name,
               sch.revision_date, sch.is_active
        FROM zuken_pdf_sheets sh
        JOIN zuken_pdf_schematics sch ON sh.schematic_id = sch.id
        WHERE 1=1 {ps_filter}
        ORDER BY sch.is_active DESC, sh.page_number ASC;
    """, ps_params)
    all_sheets = [dict(r) for r in cur.fetchall()]

    # Przygotowanie listy symboli do zbadania
    sym_tokens = set(specific_tokens)
    if circuit_devices:
        for cd in circuit_devices:
            sym_tokens.add(cd)
            clean_cd = re.sub(r"^[=+\-:]+", "", cd)
            if clean_cd:
                sym_tokens.add(clean_cd)
            # Wyciągnij pod-kody aparatów (np. ze złożonego =BOX+CRNR-X179 -> -X179, X179)
            m_dev = re.search(r"(-[A-Za-z0-9_]+)", cd)
            if m_dev:
                d_val = m_dev.group(1)
                sym_tokens.add(d_val)
                sym_tokens.add(d_val.lstrip("-"))
            for m in re.findall(r"\b([XFKM]-?[0-9]{1,4}[A-Z]?|RT-?[0-9]{1,4}|SP-?[0-9]{1,4})\b", cd.upper()):
                m_clean = m.lstrip("-")
                sym_tokens.add(m_clean)
                sym_tokens.add(f"-{m_clean}")

    if primary_symbols:
        for ps in primary_symbols:
            clean_ps = re.sub(r"^[=+\-:]+", "", ps)
            if clean_ps:
                sym_tokens.add(clean_ps)
                sym_tokens.add(f"-{clean_ps}")

    # Jeśli użytkownik szukał TYLKO ogólnego hasła (np. 12V), dopuszczamy generic_tokens
    if not has_specific and generic_tokens:
        sym_tokens.update(generic_tokens)

    sheet_sym_map = {}
    if sym_tokens:
        placeholders = ",".join("?" for _ in sym_tokens)
        cur.execute(f"""
            SELECT sym.sheet_id, sym.symbol_name, sym.symbol_clean, sym.symbol_type
            FROM zuken_pdf_symbols sym
            WHERE (sym.symbol_clean IN ({placeholders}) OR sym.symbol_name IN ({placeholders})) ORDER BY sym.id
        """, list(sym_tokens) + list(sym_tokens))
        for r in cur.fetchall():
            sh_id = r["sheet_id"]
            if sh_id not in sheet_sym_map:
                sheet_sym_map[sh_id] = []
            sheet_sym_map[sh_id].append(dict(r))

    conn.close()

    explicit_set = set(str(s) for s in (explicit_sheet_numbers or []))
    circuit_dev_set = set()
    for d in (circuit_devices or []):
        d_clean = re.sub(r"^[=+\-:]+", "", d.upper())
        if d_clean:
            circuit_dev_set.add(d_clean)
        m_dev = re.search(r"(-[A-Za-z0-9_]+)", d)
        if m_dev:
            d_val = m_dev.group(1).upper()
            circuit_dev_set.add(d_val)
            circuit_dev_set.add(d_val.lstrip("-"))
        for m in re.findall(r"\b([XFKM]-?[0-9]{1,4}[A-Z]?|RT-?[0-9]{1,4}|SP-?[0-9]{1,4})\b", d.upper()):
            m_clean = m.lstrip("-")
            circuit_dev_set.add(m_clean)
            circuit_dev_set.add(f"-{m_clean}")

    primary_sym_set = set()
    for ps in (primary_symbols or []):
        clean_p = re.sub(r"^[=+\-:]+", "", ps.upper())
        if clean_p:
            primary_sym_set.add(clean_p)
            primary_sym_set.add(f"-{clean_p}")
        for m in re.findall(r"\b([XFKM]-?[0-9]{1,4}[A-Z]?|RT-?[0-9]{1,4}|SP-?[0-9]{1,4})\b", ps.upper()):
            m_clean = m.lstrip("-")
            primary_sym_set.add(m_clean)
            primary_sym_set.add(f"-{m_clean}")

    # Kody złączy X z zapytania/obwodu (np. X300) oraz pary złącze:pin (np. X300:17)
    query_conn_codes = set()
    for ps_tok in primary_sym_set | circuit_dev_set:
        m_c = re.fullmatch(r"-?(X[0-9]{1,4}[A-Z]?)", ps_tok)
        if m_c:
            query_conn_codes.add(m_c.group(1))
    conn_pin_queries = re.findall(r"\b([XF]-?[0-9]{1,4}[A-Z]?)\s*[:.]\s*([0-9]{1,3})\b", (query or "").upper())

    scored_results = []
    max_score = 0

    OVERVIEW_SHEET_REGEX = re.compile(
        r'(=\s*BOX|=\s*CAB|BOX-CAB|INTERCONNECT|INTERFACE|OVERVIEW|HARNESS|TOPOLOGY|TOPOLOGIA|ZESTAWIENIE|ZŁĄCZA WIĄZKI)',
        re.IGNORECASE
    )

    for sh in all_sheets:
        sh_id = sh["sheet_id"]
        score = 0
        reasons = []
        matched_syms = []
        raw_upper = (sh.get("raw_text") or "").upper()
        title_upper = (sh.get("sheet_title") or "").upper()

        syms_on_sheet = sheet_sym_map.get(sh_id, [])
        sym_count = len(syms_on_sheet)
        is_overview = False
        sec_upper = (sh.get("section_code") or "").upper()
        snum_upper = str(sh.get("sheet_number") or "").upper()
        if OVERVIEW_SHEET_REGEX.search(title_upper) or OVERVIEW_SHEET_REGEX.search(sec_upper) or re.search(r'=[A-Z]{2,}', snum_upper):
            is_overview = True
        elif sym_count >= 180 and not any(k in title_upper for k in ['DOOR', 'LIGHT', 'HVAC', 'PUMP', 'RADIO', 'LOCKING', 'SIREN', 'RELAY', 'FUSE']):
            is_overview = True

        # 1. Jawne wskazanie arkusza z bazy wiedzy napraw
        if str(sh.get("sheet_number")) in explicit_set or str(sh.get("page_number")) in explicit_set:
            score += 250
            reasons.append("Wskazany w dokumentacji naprawy")

        # 2. Frazy złożone w tytule lub treści PDF (np. '12V SOCKET 3', 'MARKER LIGHT')
        for cp in compound_phrases:
            if cp in title_upper:
                score += 350 if not is_overview else 100
                reasons.append(zsmsg("rTitle", lang, v=sh["sheet_title"]))
            elif cp in raw_upper:
                score += 120 if not is_overview else 40
                reasons.append(zsmsg("rInContent", lang, v=cp))

        # 3. Zgodność z kategorią usterki lub głównym układem problemu
        is_primary_system_match = False
        query_upper = (query or "").upper()
        is_speaker_query = any(k in query_upper for k in ['GŁOŚNIK', 'GLOSNIK', 'SPEAKER', 'LAUTSPRECHER', 'LT'])

        if category and str(category).strip().upper() in title_upper:
            # Jeśli kategoria to ogólne CARNATION, ale użytkownik szuka głośnika (SPEAKER),
            # to dedykowany arkusz głośnika ma priorytet nad ogólnym arkuszem sterownika Carnation (Arkusz 5)
            if str(category).strip().upper() == "CARNATION" and is_speaker_query:
                is_primary_system_match = False
            else:
                is_primary_system_match = True
        elif any(k in title_upper for k in ['HVAC', 'KLIMATYZACJA', 'OGRZEWANIE']) and any(tok in query_upper for tok in ['TEMPERATUR', 'CZUJNIK', 'E1', 'EBERSPACHER', 'HVAC']):
            is_primary_system_match = True

        if is_primary_system_match:
            score += 2800 if not is_overview else 100
            reasons.append(zsmsg("rMainCircuit", lang, v=sh["sheet_title"]))

        # 3b. Dedykowane dopasowanie obwodów audio i głośników (rozróżnienie Radio vs Interkom vs Carnation)
        is_radio_intent = any(k in query_upper for k in ["RADIO", "RADIA", "RADIOW", "LEWY", "PRAWY", "LEFT", "RIGHT", "ENTERTAINMENT", "ENTERTAIMENT", "BALANS"])
        is_intercom_intent = any(k in query_upper for k in ["INTERCOM", "INTERKOM", "DOMOFON", "WOLFELEC"])
        is_carnation_intent = any(k in query_upper for k in ["CARNATION", "EVPSS", "KOMUNIKAT", "OSTRZEŻ", "OSTRZEZ"])

        if is_speaker_query or is_radio_intent or is_intercom_intent or is_carnation_intent:
            if is_radio_intent:
                if 'ENTERTAIMENT RADIO' in title_upper or str(sh.get('sheet_number')) == '9':
                    score += 6500
                    reasons.append(zsmsg("rRadioSheet", lang))
                elif any(k in raw_upper for k in ['SPEAKER LEFT', 'SPEAKER RIGHT', 'X239', 'X240', '-304', '-305']):
                    score += 4200
                    reasons.append(zsmsg("rRadioSpeakers", lang))
                elif 'CAB' in title_upper and is_overview and any(k in raw_upper for k in ['QC5', 'QC6', 'QC7', 'QC8', 'X305']):
                    score += 2500
                    reasons.append(zsmsg("rRadioOem", lang))
            elif is_intercom_intent:
                if 'INTERCOM' in title_upper or str(sh.get('sheet_number')) == '27':
                    score += 6500
                    reasons.append(zsmsg("rIntercomSheet", lang))
                elif any(k in raw_upper for k in ['SPEAKER INTERCOM', 'X45', 'X49', '-A101', 'LS PR', 'LS FH']):
                    score += 4200
                    reasons.append(zsmsg("rIntercomDev", lang))
            elif is_carnation_intent:
                if 'IONV MAP LIGHT SPEAKERS' in title_upper or str(sh.get('sheet_number')) == '13':
                    score += 6500
                    reasons.append(zsmsg("rCarnationCab", lang))
                elif 'PIR | PANIC' in title_upper or str(sh.get('sheet_number')) == '30':
                    score += 6000
                    reasons.append(zsmsg("rCarnationBox", lang))
                elif any(k in raw_upper for k in ['SPEAKER CARNATION', '+MID-X244', '+WAA-X258', 'LT-CAB', 'LT SALOON']):
                    score += 4500
                    reasons.append(zsmsg("rCarnationConn", lang))
            else:
                # Ogólne zapytanie o głośniki (bez sprecyzowania systemu)
                if any(k in title_upper for k in ['SPEAKER', 'SPEAKERS', 'IONV MAP LIGHT SPEAKERS', 'INTERCOM', 'ENTERTAIMENT RADIO']):
                    score += 4000
                    reasons.append(zsmsg("rAudioSheet", lang, v=sh["sheet_title"]))
                elif any(k in raw_upper for k in ['SPEAKER CARNATION', 'SPEAKER INTERCOM', 'SPEAKER LEFT', 'SPEAKER RIGHT']):
                    score += 3000
                    reasons.append(zsmsg("rAudioInst", lang))

        # 4. Dopasowanie tematu/tytułu arkusza (np. 'OUTLETS', 'HVAC', 'MARKER', 'SPEAKERS')
        for st in specific_tokens:
            if len(st) >= 3 and st in title_upper:
                score += 200 if not is_overview else 50
                reasons.append(zsmsg("rSheetTopic", lang, v=sh["sheet_title"]))
                break

        # 5. Aparaty i złącza z obwodu lub zapytania
        matched_circuit_devs = set()
        matched_primary_devices = set()
        for s in syms_on_sheet:
            sc = s["symbol_clean"].upper()
            sn = s["symbol_name"]
            if sn not in matched_syms:
                matched_syms.append(sn)

            # Sprawdź czy pasuje do kluczowych aparatów z usterki/wariantu
            is_primary = False
            if sc in primary_sym_set or sn.upper() in primary_sym_set:
                is_primary = True
            else:
                for ps_tok in primary_sym_set:
                    if len(ps_tok) >= 3 and (ps_tok == sc or ps_tok == sn.upper() or sc.endswith(ps_tok)):
                        is_primary = True
                        break

            is_circuit = False
            if sc in circuit_dev_set or sn.upper() in circuit_dev_set:
                is_circuit = True
            else:
                for cd_token in circuit_dev_set:
                    if len(cd_token) >= 3 and (cd_token == sc or cd_token == sn.upper() or sc.endswith(cd_token)):
                        is_circuit = True
                        break

            m_root = re.search(r"([XFKM][0-9]{1,4}[A-Z]?|RT[0-9]{1,4}|SP[0-9]{1,4})", sc)
            root_code = m_root.group(1) if m_root else sc

            if is_primary:
                # Dodawaj punkty tylko raz na unikalny aparat/złącze
                if root_code not in matched_primary_devices:
                    score += 500 if not is_overview else 150
                    matched_primary_devices.add(root_code)
                    reasons.append(zsmsg("rKeyConn", lang, v=sn))
                matched_circuit_devs.add(root_code)
            elif is_circuit:
                score += 80 if not is_overview else 30
                reasons.append(zsmsg("rCircuitConn", lang, v=sn))
                matched_circuit_devs.add(root_code)
            elif sc in specific_tokens or sn.upper() in specific_tokens:
                score += 40 if not is_overview else 15
                reasons.append(zsmsg("rDevice", lang, v=sn))
                matched_circuit_devs.add(root_code)
            elif not has_specific and sc in generic_tokens:
                score += 10
                reasons.append(zsmsg("rSignal", lang, v=sn))

        # 5b. Arkusz z fizycznym rysunkiem złącza (siatka pinów) lub dokładnym pinem z zapytania
        if raw_upper:
            for cc in query_conn_codes:
                pin_grid_found = False
                for m_c in re.finditer(r"(?<![A-Z0-9])-?" + re.escape(cc) + r"'?(?![A-Z0-9])", raw_upper):
                    seg = raw_upper[m_c.start():m_c.start() + 400]
                    if len(re.findall(r"\b[0-9]{1,2}/[0-9]{2}\b", seg)) >= 3:
                        pin_grid_found = True
                        break
                if pin_grid_found:
                    # Gdy zapytanie wskazuje konkretny pin złącza (X300:17), fizyczny
                    # rysunek złącza jest najwłaściwszą odpowiedzią — silniejsza premia
                    score += (800 if conn_pin_queries else 450) if not is_overview else 120
                    reasons.append(zsmsg("rConnPinout", lang, v=cc))
            for cc, pp in conn_pin_queries:
                cc_clean = cc.lstrip("-")
                if re.search(re.escape(cc_clean) + r"'?\s*[:.\-]\s*" + re.escape(pp) + r"\b", raw_upper):
                    score += 300 if not is_overview else 100
                    reasons.append(zsmsg("rExactPin", lang, v=f"{cc_clean}:{pp}"))

        # Trafienie bezpośrednie (arkusz zawiera kluczowe złącze ORAZ właściwy temat/kategorię układu)
        has_topic_match = (
            (category and str(category).strip().upper() in title_upper) or
            any(cp in title_upper for cp in compound_phrases if len(cp) >= 4) or
            any(st in title_upper for st in specific_tokens if len(st) >= 4 and st not in ["LIGHT", "SOCKET", "DOOR"]) or
            any(k in title_upper for k in ['HVAC', 'KLIMATYZACJA', 'OGRZEWANIE', 'MARKER'])
        )

        if not is_overview:
            # Schemat ideowy obwodu funkcjonalnego
            if len(matched_primary_devices) > 0:
                score += 4000
                reasons.append(zsmsg("rSchematic", lang))

                if has_topic_match:
                    score += 2000
                    reasons.append(zsmsg("rDirectHit", lang))

            # Jeśli arkusz funkcjonalny zawiera WIĘCEJ NIŻ JEDNO UNIKALNE kluczowe złącze
            if len(matched_primary_devices) >= 2:
                score += 2500 * (len(matched_primary_devices) - 1)
                reasons.append(zsmsg("rJoinSheet", lang, n=len(matched_primary_devices), v=", ".join(sorted(matched_primary_devices))))

            # Premia synergii wielopunktowej (tylko gdy arkusz ma powiązanie tematyczne)
            if len(matched_circuit_devs) >= 2 and has_topic_match:
                score += 120 * min(len(matched_circuit_devs) - 1, 10)
                reasons.append(zsmsg("rMultiConn", lang, n=len(matched_circuit_devs)))

        else:
            # Arkusze zestawienia / topologii wiązki (np. =BOX, =CAB)
            # Zawierają złącza z natury spisu wiązki, więc otrzymują umiarkowaną punktację i NIE dostają bonusu synergii
            if len(matched_primary_devices) > 0:
                score += 300
                reasons.append(zsmsg("rTopology", lang, v=", ".join(sorted(matched_primary_devices))))

            if len(matched_primary_devices) >= 2:
                score += 400
                reasons.append(zsmsg("rConnTable", lang, n=len(matched_primary_devices)))

            if len(matched_circuit_devs) >= 2:
                score += min(20 * len(matched_circuit_devs), 150)

        # 5. Słowa kluczowe w treści arkusza (raw_text)
        for st in specific_tokens:
            if len(st) >= 4 and st in raw_upper:
                cnt = raw_upper.count(st)
                score += min(cnt * 5, 30)

        # Bonus dla aktywnej roboczej wiązki
        if sh["is_active"]:
            score += 50

        # Filtrowanie szumu: jeśli zapytanie było specyficzne, arkusze o znikomej punktacji odrzucamy
        min_threshold = 40 if has_specific else 5
        if score >= min_threshold:
            if score > max_score and sh["is_active"]:
                max_score = score
            scored_results.append({
                "schematic_id": sh["schematic_id"],
                "filename": sh["filename"],
                "project_name": sh["project_name"],
                "revision_name": sh["revision_name"],
                "revision_date": sh["revision_date"],
                "is_active": sh["is_active"],
                "page_number": sh["page_number"],
                "sheet_number": sh["sheet_number"],
                "sheet_title": sh["sheet_title"],
                "section_code": sh["section_code"],
                "sheet_type": "overview" if is_overview else "circuit",
                "relevance_score": score,
                "match_reasons": list(dict.fromkeys(reasons))[:3],
                "matched_symbols": matched_syms[:8],
                "pdf_url": f"/api/zuken/pdf/view/{sh['schematic_id']}#page={sh['page_number']}"
            })

    # Sortowanie: najpierw aktywna wersja wiązki, potem najwyższy wynik relewancji, potem numer strony
    scored_results.sort(key=lambda x: (-x["is_active"], -x["relevance_score"], x["page_number"]))

    # Oznaczamy bezwzględnego zwycięzcę jako główny rekomendowany arkusz
    if scored_results:
        top_item = scored_results[0]
        if top_item["is_active"] and top_item["relevance_score"] >= 90:
            top_item["is_primary_match"] = True

    return scored_results[:limit]


def _kb_dir_for_ps(ps_code):
    """
    Zwraca ścieżkę folderu Bazy wiedzy dla danego PS: dokładne dopasowanie nazwy
    ('PS012732') albo folder zawierający kod PS w nazwie ('Walia - PS012732').
    Jeśli nic nie znaleziono — zwraca ścieżkę dokładną (do utworzenia przy uploadzie).
    """
    ps = str(ps_code or "").strip().upper()
    exact = os.path.join(BAZA_WIEDZY_DIR, ps)
    if not ps or os.path.isdir(exact):
        return exact
    try:
        for entry in sorted(os.listdir(BAZA_WIEDZY_DIR)):
            p = os.path.join(BAZA_WIEDZY_DIR, entry)
            if os.path.isdir(p) and ps in entry.upper():
                return p
    except OSError:
        pass
    return exact


def _kb_iter_files(base_dir):
    """
    Iteruje po plikach drzewa katalogu Bazy wiedzy (rekurencyjnie).
    Zwraca (full_path, rel_path, category), gdzie category to nazwa pierwszego
    podfolderu względem base_dir ('' dla plików na poziomie głównym).
    """
    for root, _, files in os.walk(base_dir):
        for f in sorted(files):
            if f.startswith("~$"):
                continue
            full = os.path.join(root, f)
            rel = os.path.relpath(full, base_dir)
            parts = rel.split(os.sep)
            category = parts[0] if len(parts) > 1 else ""
            yield full, rel, category


def _extract_doc_text(filepath):
    """Wyciąga czysty tekst z dokumentu projektu (.txt, .msg, .xlsx, .docx)."""
    ext = os.path.splitext(filepath)[1].lower()
    try:
        if ext == ".docx":
            # DOCX = zip z word/document.xml — tekst w węzłach <w:t>
            with zipfile.ZipFile(filepath) as zf:
                xml = zf.read("word/document.xml").decode("utf-8", "ignore")
            xml = re.sub(r"</w:p>", "\n", xml)
            xml = re.sub(r"</w:tr>", "\n", xml)
            xml = re.sub(r"</w:tc>", " | ", xml)
            return re.sub(r"<[^>]+>", "", xml)
        if ext == ".txt":
            for enc in ("utf-8", "cp1250", "latin-1"):
                try:
                    with open(filepath, "r", encoding=enc) as fh:
                        return fh.read()
                except UnicodeDecodeError:
                    continue
            return ""
        if ext == ".msg":
            if extract_msg is None:
                return ""
            m = extract_msg.Message(filepath)
            parts = [
                f"Temat: {m.subject or ''}",
                f"Od: {m.sender or ''}",
                f"Do: {m.to or ''}",
                f"Data: {m.date or ''}",
                "",
                m.body or ""
            ]
            try:
                m.close()
            except Exception:
                pass
            return "\n".join(parts)
        if ext == ".xlsx":
            rows = parse_xlsx_fast(filepath)
            lines = []
            for r in rows:
                vals = [str(v).strip() for v in r.values() if str(v).strip()]
                if vals:
                    lines.append(" | ".join(vals))
            return "\n".join(lines)
    except Exception as e:
        print(f"[KB DOC] Błąd ekstrakcji tekstu z {filepath}: {e}")
    return ""


def _chunk_doc_text(text, chunk_size=8000):
    """Dzieli tekst dokumentu na fragmenty ~chunk_size znaków na granicach linii."""
    chunks = []
    buf = []
    buf_len = 0
    for line in text.splitlines():
        if buf_len + len(line) > chunk_size and buf:
            chunks.append("\n".join(buf))
            buf, buf_len = [], 0
        buf.append(line)
        buf_len += len(line) + 1
    if buf:
        chunks.append("\n".join(buf))
    return chunks or [""]


def index_kb_document(filepath, ps_code=None, category="", lang="pl"):
    """
    Indeksuje dokument tekstowy projektu (.txt, .msg, .xlsx-dokument) jako wpis
    doc_kind='doc' w zuken_pdf_schematics — treść trafia do zuken_pdf_sheets
    i jest przeszukiwana przez asystenta razem z arkuszami schematów PDF.
    Zwraca (doc_id, message).
    """
    if not os.path.exists(filepath):
        return None, zsmsg("fileMissing", lang, v=filepath)

    filename = os.path.basename(filepath)
    file_size = os.path.getsize(filepath)
    file_mtime = os.path.getmtime(filepath)

    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        SELECT id FROM zuken_pdf_schematics
        WHERE (filepath = ? OR filename = ?) AND file_size = ? AND abs(file_mtime - ?) < 1 ORDER BY id
    """, (_kb_rel(filepath), filename, file_size, file_mtime))
    cached = cur.fetchone()
    if cached:
        conn.close()
        return cached["id"], zsmsg("alreadyIndexed", lang, v=filename)

    text = _extract_doc_text(filepath)
    if not text or not text.strip():
        conn.close()
        return None, zsmsg("docNoText", lang)

    info = extract_project_info_from_filename(filename, [])
    if ps_code:
        info["ps_codes"] = ps_code

    cur.execute("DELETE FROM zuken_pdf_schematics WHERE filepath = ? OR filename = ?", (_kb_rel(filepath), filename))

    chunks = _chunk_doc_text(text)
    now_iso = datetime.now().isoformat()
    cur.execute("""
        INSERT INTO zuken_pdf_schematics (
            filename, filepath, project_name, ps_code, revision_date, revision_name,
            total_pages, file_size, file_mtime, is_active, indexed_at, doc_kind, category
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
    """, (
        filename, _kb_rel(filepath), info["project_name"], info["ps_codes"],
        "", "Dokument projektu", len(chunks), file_size, file_mtime, 1, now_iso,
        "doc", category or ""
    ))
    doc_id = cur.lastrowid

    for i, chunk in enumerate(chunks):
        cur.execute("""
            INSERT INTO zuken_pdf_sheets (schematic_id, page_number, sheet_number, sheet_title, section_code, raw_text)
            VALUES (?, ?, ?, ?, ?, ?);
        """, (doc_id, i + 1, str(i + 1), filename, "", chunk))

    conn.commit()
    conn.close()
    return doc_id, zsmsg("docIndexed", lang, p=len(chunks))


def _kb_process_file(full_path, rel_path, ps_code, category, lang="pl", has_wire_len_src=False):
    """
    Przetwarza pojedynczy plik Bazy wiedzy zgodnie z klasyfikacją:
    conn/bom → import XLSX, pdf → indeksacja (schemat E3 lub manual),
    ctrl → rejestracja raportu sterownika (+indeksacja PDF), e3s → rejestracja,
    doc → indeksacja treści (.txt/.msg/.xlsx) lub rejestracja (binaria).
    """
    f = os.path.basename(full_path)
    ftype = _kb_classify_file(f)
    if not ftype:
        return {"type": "skip", "file": rel_path, "message": zsmsg("docRegistered", lang)}
    try:
        if ftype == "bom":
            items_cnt, devs_cnt, msg = import_zuken_bom_xlsx(full_path, ps_code=ps_code, lang=lang)
            return {"type": "bom_xlsx", "file": rel_path, "articles": items_cnt, "devices": devs_cnt, "message": msg}
        if ftype == "conn":
            count, msg = import_zuken_xlsx(full_path, ps_code=ps_code, lang=lang,
                                           has_wire_len_src=has_wire_len_src)
            return {"type": "xlsx", "file": rel_path, "connections": count, "message": msg}
        if ftype == "wires":
            count, msg = import_wire_lengths_xlsx(full_path, ps_code=ps_code, lang=lang)
            return {"type": "wires_xlsx", "file": rel_path, "wires": count, "message": msg}
        if ftype == "pdf":
            # Schemat E3 = PDF na poziomie głównym lub z kodem PS w nazwie;
            # PDF-y w podfolderach-kategoriach bez kodu PS = dokumentacja urządzeń.
            doc_kind = "schematic" if _kb_pdf_is_schematic(f, category, ps_code) else "manual"
            sch_id, sym_count, msg = index_zuken_pdf(full_path, ps_code=ps_code, doc_kind=doc_kind, category=category, lang=lang)
            return {"type": "pdf", "file": rel_path, "schematic_id": sch_id, "symbols": sym_count, "message": msg}
        if ftype == "e3s":
            return {"type": "e3s", "file": rel_path, "message": zsmsg("e3sRegistered", lang)}
        if ftype == "ctrl":
            # PDF-owy raport konfiguracyjny (np. Acetech) dodatkowo indeksujemy jako dokumentację;
            # raport .docx (np. Inomatic) indeksujemy tekstowo jak dokument.
            if f.lower().endswith(".pdf"):
                index_zuken_pdf(full_path, ps_code=ps_code, doc_kind="manual", category=category, lang=lang)
            elif f.lower().endswith((".docx", ".doc")):
                index_kb_document(full_path, ps_code=ps_code, category=category, lang=lang)
            return {"type": "ctrl", "file": rel_path, "message": zsmsg("ctrlRegistered", lang)}
        if ftype == "doc":
            ext = os.path.splitext(f)[1].lower()
            if ext in (".txt", ".msg", ".xlsx", ".docx"):
                doc_id, msg = index_kb_document(full_path, ps_code=ps_code, category=category, lang=lang)
                if doc_id is None:
                    # brak tekstu do zaindeksowania (np. pusty plik) — traktujemy jak zarejestrowany,
                    # inaczej plik wisiałby w statusie jako „nowy” w nieskończoność
                    return {"type": "doc", "file": rel_path, "message": msg}
                return {"type": "doc", "file": rel_path, "schematic_id": doc_id, "message": msg}
            return {"type": "doc", "file": rel_path, "message": zsmsg("docRegistered", lang)}
    except Exception as ex:
        return {"type": "error", "file": rel_path, "message": str(ex)}


def sync_all_knowledge_base(lang="pl"):
    """Skanuje katalog Baza wiedzy (wraz z podfolderami-kategoriami) i importuje pliki."""
    init_zuken_tables()
    if not os.path.exists(BAZA_WIEDZY_DIR):
        return {"status": "error", "message": zsmsg("kbDirMissing", lang, v=BAZA_WIEDZY_DIR)}

    results = []
    for root, dirs, files in os.walk(BAZA_WIEDZY_DIR):
        for f in sorted(files):
            full_path = os.path.join(root, f)
            rel = os.path.relpath(full_path, BAZA_WIEDZY_DIR)
            parts = rel.split(os.sep)
            # Pierwszy poziom = folder projektu PS; głębiej = kategoria dokumentu.
            if parts[0].lower() == "zdjecia_komponentow":
                continue
            if parts[0].lower() == KB_COMPONENTS_DIR.lower():
                if len(parts) > 1 and _kb_classify_file(f) in ("pdf", "doc"):
                    results.append(_kb_process_file(full_path, rel, None, KB_COMPONENTS_DIR, lang))
                continue
            ps_hint = parts[0].upper() if len(parts) > 1 and re.match(r"^PS\d+", parts[0], re.I) else None
            category = parts[1] if len(parts) > 2 else ""
            res = _kb_process_file(full_path, rel, ps_hint, category, lang)
            if ps_hint and re.match(r"^PS\d+$", ps_hint) and len(parts) > 1:
                _kb_manifest_mark(ps_hint, os.path.join(*parts[1:]), full_path, res)
            results.append(res)

    return {"status": "success", "results": results}


def sync_components_knowledge_base(lang="pl"):
    """Indeksuje dokumentację w Baza wiedzy/Komponenty bez skanowania projektów PS."""
    init_zuken_tables()
    root = os.path.join(BAZA_WIEDZY_DIR, KB_COMPONENTS_DIR)
    if not os.path.isdir(root):
        return {"status": "success", "results": []}
    results = []
    for dirpath, _dirs, files in os.walk(root):
        for f in sorted(files):
            full_path = os.path.join(dirpath, f)
            rel = os.path.relpath(full_path, BAZA_WIEDZY_DIR)
            if _kb_classify_file(f) in ("pdf", "doc", "ctrl"):
                results.append(_kb_process_file(full_path, rel, None, KB_COMPONENTS_DIR, lang))
    return {"status": "success", "results": results}


# ═══════════════════════════════════════════════════════════════════
# BAZA WIEDZY DLA PROJEKTU PS — STATUS PLIKÓW, UPLOAD I PRZETWARZANIE
# ═══════════════════════════════════════════════════════════════════

# Typy plików rozpoznawane w folderze Bazy wiedzy projektu PS.
# Kolejność = kolejność wyświetlania na liście kontrolnej w UI.
# "ctrl" = raport konfiguracyjny sterownika (Carnation HTML, Acetech PDF,
# Inomatic .app — binarny, bez parsowania).
KB_FILE_TYPES = ("conn", "wires", "bom", "pdf", "manual", "e3s", "ctrl")
KB_REQUIRED_TYPES = ("conn", "bom", "pdf")
KB_ALLOWED_EXTENSIONS = (".xlsx", ".pdf", ".e3s", ".html", ".htm", ".xml", ".json", ".csv", ".txt",
                         ".msg", ".png", ".jpg", ".jpeg", ".actp", ".app", ".docx", ".doc")

# Wzorce w nazwach plików wskazujące na raport konfiguracyjny sterownika
# (używane m.in. by PDF-y Acetech nie lądowały w slocie „schemat PDF").
_KB_CTRL_NAME_RE = re.compile(r"(acetech|carnation|genesis|evpss|inomatic|config|konfigurac|controller|sterownik)", re.I)


def _kb_pdf_is_schematic(filename, category, ps_code):
    """
    Schemat E3 = PDF na poziomie głównym folderu projektu lub z kodem PS
    w nazwie. PDF w podfolderze-kategorii bez kodu PS = dokumentacja
    urządzenia (doc_kind 'manual').
    """
    return not category or bool(ps_code and ps_code in (filename or "").upper())


def _kb_classify_file(filename):
    """Klasyfikuje plik z folderu Bazy wiedzy do typu KB (conn/bom/pdf/e3s/ctrl/doc)."""
    if not filename or filename.startswith("~$"):
        return None
    f_lower = filename.lower()
    if f_lower.endswith(".xlsx"):
        if "bom" in f_lower:
            return "bom"
        if "przewod" in f_lower or "wire" in f_lower:
            # tabela „Właściwości przewodu" z E3 — długości przewodów
            return "wires"
        if "connection" in f_lower or "_con" in f_lower or "conn" in f_lower:
            return "conn"
        # inne XLSX (np. WAS_ListOfOperations) = dokument projektu, nie lista połączeń
        return "doc"
    if f_lower.endswith(".pdf"):
        return "ctrl" if _KB_CTRL_NAME_RE.search(f_lower) else "pdf"
    if f_lower.endswith(".e3s"):
        return "e3s"
    # .app = plik konfiguracyjny sterownika Inomatic (binarny, bez parsowania);
    # raportem sterownika bywa też .docx z nazwą sterownika (np. instrukcja_Inomatic).
    if f_lower.endswith((".html", ".htm", ".xml", ".json", ".csv", ".app")):
        return "ctrl"
    if f_lower.endswith((".docx", ".doc")) and _KB_CTRL_NAME_RE.search(f_lower):
        return "ctrl"
    if f_lower.endswith((".txt", ".msg", ".png", ".jpg", ".jpeg", ".actp", ".docx", ".doc")):
        return "doc"
    return None


# Rozszerzenia, których treść jest indeksowana tekstowo (zuken_pdf_sheets) —
# plik bez wpisu w indeksie nie może być uznany za przetworzony.
_KB_TEXT_INDEXED_EXT = (".pdf", ".txt", ".msg", ".docx")


def _kb_scan_entries(kb_dir):
    """Skan folderu PS: [(rel, category, name, ftype, size, mtime)] (ftype=None → plik ignorowany)."""
    entries = []
    if not kb_dir or not os.path.isdir(kb_dir):
        return entries
    for full, rel, category in _kb_iter_files(kb_dir):
        try:
            st = os.stat(full)
        except OSError:
            continue
        name = os.path.basename(full)
        entries.append((rel, category, name, _kb_classify_file(name), st.st_size, st.st_mtime))
    return entries


def _kb_manifest_mark(ps_code, rel, full_path, result):
    """Zapisuje w manifeście stan pliku (rozmiar, mtime) po udanym przetworzeniu."""
    if not ps_code or not result or result.get("type") in ("error", "skip"):
        return
    if "schematic_id" in result and result["schematic_id"] is None:
        return
    try:
        st = os.stat(full_path)
    except OSError:
        return
    conn = get_db()
    try:
        conn.execute("""
            INSERT INTO zuken_kb_files (ps_code, rel_path, kind, size, mtime, processed_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(ps_code, rel_path) DO UPDATE SET
                kind=excluded.kind, size=excluded.size, mtime=excluded.mtime,
                processed_at=excluded.processed_at;
        """, (ps_code, rel, _kb_classify_file(os.path.basename(full_path)),
              st.st_size, st.st_mtime, datetime.now().isoformat()))
        conn.commit()
    finally:
        conn.close()


def _kb_manifest_load(ps_code, entries, has_summaries):
    """
    Wczytuje manifest PS ({rel: (size, mtime)}). Gdy manifest jest pusty, a projekt
    był już przetworzony przed wprowadzeniem manifestu — jednorazowo go zasiewa
    z istniejących wpisów (indeks PDF/dokumentów, import XLSX), by wszystkie
    dotychczasowe pliki nie pojawiły się jako „nowe".
    """
    conn = get_db()
    try:
        rows = conn.execute("SELECT rel_path, size, mtime FROM zuken_kb_files WHERE ps_code = ?;", (ps_code,)).fetchall()
        if rows:
            return {r["rel_path"]: (r["size"], r["mtime"]) for r in rows}
        now = datetime.now().isoformat()
        manifest = {}
        for rel, _cat, name, ftype, size, mtime in entries:
            if not ftype:
                continue
            ext = os.path.splitext(name)[1].lower()
            ok = bool(conn.execute(
                "SELECT 1 FROM zuken_pdf_schematics WHERE filename = ? AND file_size = ? AND abs(file_mtime - ?) < 1;",
                (name, size, mtime)).fetchone())
            if not ok and ftype in ("conn", "bom"):
                row = conn.execute("SELECT imported_at FROM zuken_projects WHERE filename = ? AND UPPER(TRIM(ps_codes)) = ?;",
                                   (name, ps_code)).fetchone()
                try:
                    ok = bool(row and row["imported_at"] and datetime.fromisoformat(row["imported_at"]).timestamp() >= mtime)
                except ValueError:
                    ok = False
            if not ok and has_summaries and ftype not in ("conn", "bom"):
                ok = not (ext in _KB_TEXT_INDEXED_EXT or (ftype == "doc" and ext == ".xlsx"))
            if ok:
                manifest[rel] = (size, mtime)
                conn.execute("""
                    INSERT OR IGNORE INTO zuken_kb_files (ps_code, rel_path, kind, size, mtime, processed_at)
                    VALUES (?, ?, ?, ?, ?, ?);
                """, (ps_code, rel, ftype, size, mtime, now))
        conn.commit()
        return manifest
    finally:
        conn.close()


def _kb_find_orphans(ps_code, kb_dir, entries):
    """
    Wpisy bazy wskazujące na pliki, których nie ma już w folderze PS. Dopasowanie
    po NAZWIE pliku (ścieżki absolutne zmieniają się przy przenoszeniu katalogu):
    - pdfs: wpisy indeksu PDF/dokumentów bez pliku o tej nazwie w folderze,
    - projects: importy XLSX (połączenia/BOM) bez pliku o tej nazwie,
    - relocated: plik jest, rozmiar i mtime się zgadzają, ale zapisana ścieżka jest stara.
    """
    by_name = {}
    for rel, _cat, name, _ft, size, mtime in entries:
        by_name.setdefault(name.lower(), []).append((rel, size, mtime))
    res = {"pdfs": [], "projects": [], "relocated": []}
    if not entries:
        return res
    conn = get_db()
    try:
        for r in conn.execute("""
            SELECT id, filename, filepath, file_size, file_mtime, COALESCE(doc_kind, 'schematic') AS doc_kind
            FROM zuken_pdf_schematics WHERE UPPER(TRIM(ps_code)) = ? ORDER BY id;
        """, (ps_code,)):
            cands = by_name.get((r["filename"] or "").lower())
            if not cands:
                res["pdfs"].append({"id": r["id"], "filename": r["filename"], "doc_kind": r["doc_kind"]})
                continue
            match = next((c for c in cands if c[1] == r["file_size"] and abs(c[2] - (r["file_mtime"] or 0)) < 1), None)
            if match:
                new_path = os.path.join(kb_dir, match[0])
                if os.path.normcase(os.path.normpath(_kb_abs(r["filepath"] or ""))) != os.path.normcase(os.path.normpath(new_path)):
                    res["relocated"].append({"id": r["id"], "filename": r["filename"], "filepath": new_path})
        for r in conn.execute("SELECT id, filename FROM zuken_projects WHERE UPPER(TRIM(ps_codes)) = ?;", (ps_code,)):
            if (r["filename"] or "").lower() not in by_name:
                res["projects"].append({"id": r["id"], "filename": r["filename"]})
    finally:
        conn.close()
    return res


def kb_cleanup_orphans(ps_code):
    """
    Usuwa z bazy wpisy plików, których nie ma już w folderze PS (indeks PDF/dokumentów
    wraz z arkuszami i symbolami, importy XLSX wraz z połączeniami i BOM, wiersze
    manifestu) oraz poprawia stare ścieżki przeniesionych plików. Nie robi nic,
    gdy folder PS nie istnieje lub jest pusty (nie kasujemy danych przy odpiętym dysku).
    """
    ps_code = str(ps_code or "").strip().upper()
    kb_dir = _kb_dir_for_ps(ps_code)
    entries = _kb_scan_entries(kb_dir)
    out = {"pdfs": [], "projects": [], "relocated": [], "manifest": 0}
    if not entries:
        return out
    orph = _kb_find_orphans(ps_code, kb_dir, entries)
    current = {e[0] for e in entries}
    conn = get_db()
    try:
        cur = conn.cursor()
        schematic_removed = False
        for p in orph["pdfs"]:
            for tbl in ("zuken_pdf_symbols", "zuken_pdf_sheets", "zuken_pdf_labelpos", "zuken_pdf_textpos"):
                cur.execute(f"DELETE FROM {tbl} WHERE schematic_id = ?;", (p["id"],))
            cur.execute("DELETE FROM zuken_pdf_schematics WHERE id = ?;", (p["id"],))
            schematic_removed = schematic_removed or p["doc_kind"] == "schematic"
            out["pdfs"].append(p["filename"])
        if schematic_removed:
            _apply_active_schematic(cur, ps_code)
        for p in orph["projects"]:
            cur.execute("DELETE FROM zuken_bom_devices WHERE bom_item_id IN (SELECT id FROM zuken_bom_items WHERE project_id = ?);", (p["id"],))
            cur.execute("DELETE FROM zuken_bom_items WHERE project_id = ?;", (p["id"],))
            cur.execute("DELETE FROM zuken_connections WHERE project_id = ?;", (p["id"],))
            cur.execute("DELETE FROM zuken_projects WHERE id = ?;", (p["id"],))
            out["projects"].append(p["filename"])
        for p in orph["relocated"]:
            cur.execute("UPDATE zuken_pdf_schematics SET filepath = ? WHERE id = ?;", (_kb_rel(p["filepath"]), p["id"]))
            out["relocated"].append(p["filename"])
        for (rel,) in cur.execute("SELECT rel_path FROM zuken_kb_files WHERE ps_code = ?;", (ps_code,)).fetchall():
            if rel not in current:
                cur.execute("DELETE FROM zuken_kb_files WHERE ps_code = ? AND rel_path = ?;", (ps_code, rel))
                out["manifest"] += 1
        conn.commit()
    finally:
        conn.close()
    return out


def get_ps_kb_sync_summary(ps_code):
    """
    Lekkie podsumowanie stanu synchronizacji Bazy wiedzy jednego PS (bez listy
    dokumentów, kandydatów sterownika itp.) — do banera/kropki statusu w UI.
    """
    init_zuken_tables()
    ps_code = str(ps_code or "").strip().upper()
    kb_dir = _kb_dir_for_ps(ps_code)
    entries = _kb_scan_entries(kb_dir)
    out = {"ps_code": ps_code, "has_files": bool(entries), "has_e3s": False, "has_pdf": False, "new": 0, "changed": 0, "removed": 0, "relocated": 0,
           "required_missing": list(KB_REQUIRED_TYPES), "needs_processing": False}
    if not entries:
        return out
    conn = get_db()
    try:
        has_summaries = bool(conn.execute("SELECT 1 FROM zuken_ps_summaries WHERE ps_code = ?;", (ps_code,)).fetchone())
    finally:
        conn.close()
    manifest = _kb_manifest_load(ps_code, entries, has_summaries)
    present = set()
    for rel, category, name, ftype, size, mtime in entries:
        if not ftype:
            continue
        present.add(ftype)
        prev = manifest.get(rel)
        if prev is None:
            out["new"] += 1
        elif prev[0] != size or abs((prev[1] or 0) - mtime) >= 1:
            out["changed"] += 1
    out["required_missing"] = [k for k in KB_REQUIRED_TYPES if k not in present]
    out["has_e3s"] = "e3s" in present
    out["has_pdf"] = "pdf" in present
    current = {e[0] for e in entries}
    gone = {os.path.basename(r) for r in manifest if r not in current}
    orph = _kb_find_orphans(ps_code, kb_dir, entries)
    gone |= {o["filename"] for o in orph["pdfs"]} | {o["filename"] for o in orph["projects"]}
    out["removed"] = len(gone)
    out["relocated"] = len(orph["relocated"])
    out["needs_processing"] = bool(out["new"] or out["changed"] or out["removed"] or out["relocated"] or not has_summaries)
    return out


def get_kb_sync_overview():
    """Podsumowanie synchronizacji Bazy wiedzy dla wszystkich folderów projektów PS ({ps: summary})."""
    result = {}
    if not os.path.isdir(BAZA_WIEDZY_DIR):
        return result
    for entry in sorted(os.listdir(BAZA_WIEDZY_DIR)):
        if not os.path.isdir(os.path.join(BAZA_WIEDZY_DIR, entry)):
            continue
        m = re.search(r"PS\d{4,}", entry, re.I)
        if not m:
            continue
        ps = m.group(0).upper()
        try:
            summ = get_ps_kb_sync_summary(ps)
        except Exception:
            continue
        if summ["has_files"]:
            result[ps] = summ
    return result


KB_MANUAL_SUBDIR = "Dokumentacje urzadzen"


def _active_schematic_name(cur, ps_code):
    row = cur.execute("""SELECT filename FROM zuken_pdf_schematics WHERE UPPER(TRIM(ps_code)) = ? AND is_active = 1
                         AND COALESCE(doc_kind, 'schematic') = 'schematic' ORDER BY id;""", (ps_code,)).fetchone()
    return (row[0] if row else "") or ""


def _kb_flag_stale(cur, ps_code, filename):
    """Oznacza plik w manifeście jako zmieniony (rozmiar -1), żeby status podpowiedział „Przetwórz”
    — używane, gdy zmiana aktywnego schematu unieważnia wygenerowane zestawienia."""
    for (rel,) in cur.execute("SELECT rel_path FROM zuken_kb_files WHERE ps_code = ?;", (ps_code,)).fetchall():
        if os.path.basename(rel).lower() == (filename or "").lower():
            cur.execute("UPDATE zuken_kb_files SET size = -1 WHERE ps_code = ? AND rel_path = ?;", (ps_code, rel))


def get_main_e3s_setting(ps_code):
    init_zuken_tables()
    conn = get_db()
    try:
        row = conn.execute("SELECT main_e3s FROM zuken_controller_settings WHERE ps_code = ?;",
                           (str(ps_code or "").strip().upper(),)).fetchone()
        return (row[0] if row else "") or ""
    finally:
        conn.close()


def resolve_main_e3s(ps_code):
    """
    Główny plik .e3s projektu (ścieżka względna w folderze PS, '' gdy brak):
    1) wskazany przez użytkownika, 2) o tej samej nazwie co aktywny schemat PDF,
    3) jedyny, 4) najnowszy.
    """
    ps = str(ps_code or "").strip().upper()
    kb_dir = _kb_dir_for_ps(ps)
    items = []
    for full, rel, _cat in _kb_iter_files(kb_dir) if os.path.isdir(kb_dir) else []:
        if _cat != KB_MANUAL_SUBDIR and full.lower().endswith(".e3s"):
            items.append((rel, os.path.getmtime(full)))
    if not items:
        return ""
    setting = get_main_e3s_setting(ps).lower()
    if setting:
        for rel, _m in items:
            if os.path.basename(rel).lower() == setting:
                return rel
    conn = get_db()
    try:
        active = _active_schematic_name(conn.cursor(), ps)
    finally:
        conn.close()
    stem = os.path.splitext(active)[0].lower()
    if stem:
        for rel, _m in items:
            if os.path.splitext(os.path.basename(rel))[0].lower() == stem:
                return rel
    if len(items) == 1:
        return items[0][0]
    return max(items, key=lambda x: x[1])[0]


def set_main_e3s(ps_code, rel, lang="pl"):
    init_zuken_tables()
    ps = str(ps_code or "").strip().upper()
    full = os.path.normpath(os.path.join(_kb_dir_for_ps(ps), rel or ""))
    if not os.path.isfile(full) or not full.lower().endswith(".e3s"):
        return {"status": "error", "error": zsmsg("e3sMissing", lang, v=rel)}
    name = os.path.basename(full)
    conn = get_db()
    try:
        conn.execute("""
            INSERT INTO zuken_controller_settings (ps_code, main_e3s) VALUES (?, ?)
            ON CONFLICT(ps_code) DO UPDATE SET main_e3s = excluded.main_e3s;
        """, (ps, name))
        conn.commit()
    finally:
        conn.close()
    return {"status": "success", "main": name}


def open_main_file(ps_code, kind, lang="pl"):
    """Otwiera główny plik projektu: kind='e3s' (Zuken E3) albo 'pdf' (aktywny schemat PDF)."""
    ps = str(ps_code or "").strip().upper()
    kb_dir = _kb_dir_for_ps(ps)
    if kind == "e3s":
        rel = resolve_main_e3s(ps)
        if not rel:
            return {"status": "error", "error": zsmsg("kbNoMainFile", lang, v=ps)}
        ok, msg = open_in_zuken(os.path.join(kb_dir, rel), lang=lang)
        return {"status": "success" if ok else "error", "file": rel, "message": msg, "error": None if ok else msg}
    conn = get_db()
    try:
        name = _active_schematic_name(conn.cursor(), ps)
    finally:
        conn.close()
    target = ""
    for full, rel, _cat in _kb_iter_files(kb_dir) if os.path.isdir(kb_dir) else []:
        if os.path.basename(full).lower() == name.lower():
            target = full
            break
    if not name or not target:
        return {"status": "error", "error": zsmsg("kbNoMainFile", lang, v=ps)}
    ok, msg = open_pdf_in_system(target, lang=lang)
    return {"status": "success" if ok else "error", "file": os.path.basename(target), "message": msg,
            "error": None if ok else msg}


def _controller_effective(ps_code):
    """Plik raportu sterownika faktycznie używany przez Asystenta (wg ustawień lub auto-detekcji)."""
    try:
        typ, name, parsed = _controller_parsed(ps_code)
    except Exception:
        return {"type": "", "name": "", "file": ""}
    f = (parsed or {}).get("filename", "") if parsed else ""
    rel = ""
    kb_dir = _kb_dir_for_ps(ps_code)
    if parsed:
        # parser zwraca sam basename — ścieżkę ustalamy po tożsamości obiektu w cache
        # (w folderze mogą leżeć dwa pliki o tej samej nazwie)
        for cand in _controller_report_files(ps_code):
            if _CONTROLLER_CACHE.get(cand) is parsed:
                rel = os.path.relpath(cand, kb_dir)
                break
    if not f:
        forced = (get_controller_settings(ps_code).get("controller_file") or "").strip()
        f = os.path.basename(forced)
        rel = forced.replace("/", os.sep) if forced else ""
    return {"type": typ or "", "name": name or "", "file": f, "rel": rel}


def get_main_schematic(ps_code):
    """Nazwa pliku wskazanego przez użytkownika jako główny schemat projektu ('' = automat: najnowsza rewizja)."""
    init_zuken_tables()
    conn = get_db()
    try:
        row = conn.execute("SELECT main_schematic FROM zuken_controller_settings WHERE ps_code = ?;",
                           (str(ps_code or "").strip().upper(),)).fetchone()
        return (row[0] if row else "") or ""
    finally:
        conn.close()


def set_main_schematic(ps_code, rel, lang="pl"):
    """Wskazuje główny schemat projektu (plik PDF z folderu PS) i od razu przelicza aktywną rewizję."""
    init_zuken_tables()
    ps = str(ps_code or "").strip().upper()
    kb_dir = _kb_dir_for_ps(ps)
    full = os.path.normpath(os.path.join(kb_dir, rel or ""))
    name = os.path.basename(full)
    if not os.path.isfile(full) or not name.lower().endswith(".pdf"):
        return {"status": "error", "error": zsmsg("kbNotSchematic", lang, v=name or rel)}
    # plik musi być zaindeksowany jako schemat E3 — przy nowym zlecamy indeksację
    category = rel.split(os.sep)[0] if os.sep in rel else ""
    res = _kb_process_file(full, rel, ps, category, lang)
    _kb_manifest_mark(ps, rel, full, res)
    conn = get_db()
    try:
        cur = conn.cursor()
        prev = _active_schematic_name(cur, ps)
        cur.execute("""
            INSERT INTO zuken_controller_settings (ps_code, main_schematic) VALUES (?, ?)
            ON CONFLICT(ps_code) DO UPDATE SET main_schematic = excluded.main_schematic;
        """, (ps, name))
        _apply_active_schematic(cur, ps)
        if prev.lower() != name.lower():
            _kb_flag_stale(cur, ps, name)
        conn.commit()
    finally:
        conn.close()
    return {"status": "success", "main": name}


def kb_move_file(ps_code, rel, subdir=KB_MANUAL_SUBDIR, lang="pl"):
    """
    Przenosi plik w obrębie folderu projektu do podfolderu (domyślnie dokumentacja
    urządzeń), po czym od razu odświeża jego wpis w indeksie i manifeście — plik przestaje
    być traktowany jako schemat E3. Nic nie usuwa.
    """
    init_zuken_tables()
    ps = str(ps_code or "").strip().upper()
    kb_dir = _kb_dir_for_ps(ps)
    src = os.path.normpath(os.path.join(kb_dir, rel or ""))
    root = os.path.normcase(os.path.abspath(kb_dir)) + os.sep
    if not os.path.normcase(os.path.abspath(src)).startswith(root) or not os.path.isfile(src):
        return {"status": "error", "error": zsmsg("fileMissing", lang, v=rel)}
    subdir = (subdir or KB_MANUAL_SUBDIR).strip()
    if subdir in (".", "..") or "/" in subdir or "\\" in subdir:
        return {"status": "error", "error": zsmsg("kbBadSubdir", lang, v=subdir)}
    dest_dir = os.path.join(kb_dir, subdir)
    dest = os.path.join(dest_dir, os.path.basename(src))
    if os.path.exists(dest):
        return {"status": "error", "error": zsmsg("kbMoveExists", lang, v=os.path.basename(src))}
    os.makedirs(dest_dir, exist_ok=True)
    shutil.move(src, dest)
    new_rel = os.path.relpath(dest, kb_dir)
    name = os.path.basename(dest)
    conn = get_db()
    try:
        conn.execute("DELETE FROM zuken_kb_files WHERE ps_code = ? AND rel_path = ?;", (ps, rel))
        row = conn.execute("SELECT main_schematic, main_e3s, controller_file FROM zuken_controller_settings WHERE ps_code = ?;", (ps,)).fetchone()
        if row:
            if (row[0] or "").lower() == name.lower():
                conn.execute("UPDATE zuken_controller_settings SET main_schematic = '' WHERE ps_code = ?;", (ps,))
            if (row[1] or "").lower() == name.lower():
                conn.execute("UPDATE zuken_controller_settings SET main_e3s = '' WHERE ps_code = ?;", (ps,))
            if (row[2] or "").replace("\\", "/").lower() == rel.replace("\\", "/").lower():
                conn.execute("UPDATE zuken_controller_settings SET controller_file = '' WHERE ps_code = ?;", (ps,))
        conn.commit()
    finally:
        conn.close()
    conn = get_db()
    try:
        prev_active = _active_schematic_name(conn.cursor(), ps)
    finally:
        conn.close()
    res = _kb_process_file(dest, new_rel, ps, subdir, lang)
    _kb_manifest_mark(ps, new_rel, dest, res)
    conn = get_db()
    try:
        cur = conn.cursor()
        _apply_active_schematic(cur, ps)
        now_active = _active_schematic_name(cur, ps)
        if now_active.lower() != prev_active.lower():
            _kb_flag_stale(cur, ps, now_active)
        conn.commit()
    finally:
        conn.close()
    return {"status": "success", "rel": new_rel}


_CONN_LEN_CACHE = {}


def _conn_xlsx_has_lengths(filepath):
    """True, gdy lista połączeń XLSX ma kolumnę Lenght/Length wypełnioną
    — wtedy osobny plik długości przewodów nie jest potrzebny."""
    try:
        mt = os.path.getmtime(filepath)
    except OSError:
        return False
    hit = _CONN_LEN_CACHE.get(filepath)
    if hit and hit[0] == mt:
        return hit[1]
    ok = False
    try:
        len_col = ""
        for r in parse_xlsx_fast(filepath)[:40]:
            for col, val in r.items():
                if "lenght" in str(val).lower() or "length" in str(val).lower():
                    len_col = col
                    break
            if len_col:
                break
        if len_col:
            for r in parse_xlsx_fast(filepath):
                if str(r.get(len_col) or "").strip():
                    ok = True
                    break
    except Exception:
        ok = False
    _CONN_LEN_CACHE[filepath] = (mt, ok)
    return ok


def get_ps_kb_files_status(ps_code, lang="pl"):
    """
    Zwraca szczegółową listę kontrolną plików Bazy wiedzy dla projektu PS.
    Dla każdego typu (conn/bom/pdf/e3s/html) podaje znalezione nazwy plików,
    czy typ jest wymagany oraz stan wygenerowanych zestawień Asystenta.
    Dodatkowo: stan synchronizacji plików z bazą (`sync`: nowe/zmienione/usunięte,
    wpisy-sieroty, `needs_processing`) i podpowiedzi kolejnych kroków (`next_steps`).
    """
    init_zuken_tables()
    ps_code = str(ps_code or "").strip().upper()
    folder_path = _kb_dir_for_ps(ps_code) if ps_code else ""

    # Skan rekurencyjny — podfoldery pełnią rolę kategorii dokumentów projektu
    entries = []
    if ps_code and os.path.isdir(folder_path):
        try:
            entries = _kb_scan_entries(folder_path)
        except Exception:
            entries = []
    all_files = [(rel, category, name, size) for rel, category, name, _ft, size, _mt in entries]

    has_summaries_row = False
    try:
        conn = get_db()
        has_summaries_row = bool(conn.execute("SELECT 1 FROM zuken_ps_summaries WHERE ps_code = ?;", (ps_code,)).fetchone())
        conn.close()
    except Exception:
        pass
    manifest = _kb_manifest_load(ps_code, entries, has_summaries_row) if entries else {}
    mtimes = {e[0]: e[5] for e in entries}

    by_type = {k: [] for k in KB_FILE_TYPES}
    documents = []
    sync_new, sync_changed = [], []
    for rel, category, name, size in all_files:
        tkey = _kb_classify_file(name)
        state = None
        if tkey:
            prev = manifest.get(rel)
            if prev is None:
                state = "new"
                sync_new.append(rel)
            elif prev[0] != size or abs((prev[1] or 0) - mtimes.get(rel, 0)) >= 1:
                state = "changed"
                sync_changed.append(rel)
            else:
                state = "ok"
        # PDF w podfolderze-kategorii bez kodu PS w nazwie to dokumentacja
        # urządzenia, nie schemat E3 — pokazujemy ją w osobnym slocie 'manual'.
        if category == KB_MANUAL_SUBDIR and tkey in ("pdf", "e3s", "ctrl"):
            # podfolder dokumentacji urządzeń: plik jest dokumentacją, a nie schematem/raportem
            tkey = "manual" if name.lower().endswith(".pdf") else "doc"
        elif tkey == "pdf" and not _kb_pdf_is_schematic(name, category, ps_code):
            tkey = "manual"
        if tkey in by_type:
            by_type[tkey].append(rel)
        documents.append({
            "name": name,
            "rel": rel,
            "category": category,
            "kind": tkey or "file",
            "size": size,
            "mtime": datetime.fromtimestamp(mtimes.get(rel, 0)).strftime("%Y-%m-%d") if mtimes.get(rel) else "",
            "state": state,
            "pages": 0,
            "is_main": False,
            "indexed": False
        })

    # Oznacz pliki już zaindeksowane (schematy, manuale, dokumenty tekstowe)
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("""SELECT filepath, filename, total_pages, is_active, COALESCE(doc_kind, 'schematic') AS doc_kind
                       FROM zuken_pdf_schematics WHERE ps_code = ? ORDER BY id""", (ps_code,))
        idx_rows = cur.fetchall()
        conn.close()
        indexed_paths = {os.path.normcase(os.path.normpath(_kb_abs(r[0]))) for r in idx_rows}
        idx_by_name = {(r[1] or "").lower(): r for r in idx_rows}
        for d in documents:
            hit = idx_by_name.get(d["name"].lower())
            d["indexed"] = (os.path.normcase(os.path.normpath(os.path.join(folder_path, d["rel"]))) in indexed_paths or hit is not None)
            if hit is not None:
                d["pages"] = hit["total_pages"] or 0
                d["is_main"] = bool(hit["is_active"]) and hit["doc_kind"] == "schematic"
    except Exception:
        pass

    main_e3s_rel = resolve_main_e3s(ps_code) if by_type.get("e3s") else ""
    controller_eff = _controller_effective(ps_code) if by_type.get("ctrl") else {"type": "", "name": "", "file": "", "rel": ""}
    for d in documents:
        if d["kind"] == "e3s" and main_e3s_rel:
            d["is_main"] = d["rel"] == main_e3s_rel
        if d["kind"] == "ctrl" and controller_eff["file"]:
            d["is_main"] = (d["rel"] == controller_eff["rel"]) if controller_eff.get("rel")                 else d["name"].lower() == controller_eff["file"].lower()

    # Długości przewodów mogą pochodzić wprost z listy połączeń (kolumna
    # „Lenght" w eksporcie E3) — wtedy osobny plik „Właściwości przewodu"
    # nie jest potrzebny, a slot pokazuje źródło zamiast „brak pliku".
    conn_len_src = [rel for rel in by_type["conn"]
                    if _conn_xlsx_has_lengths(os.path.join(folder_path, rel))]

    types = []
    for key in KB_FILE_TYPES:
        entry = {
            "key": key,
            "required": key in KB_REQUIRED_TYPES,
            "found": bool(by_type[key]),
            "files": by_type[key]
        }
        if key == "wires" and conn_len_src:
            entry["via_conn"] = conn_len_src
            if not entry["found"]:
                entry["found"] = True
        types.append(entry)

    has_summaries = False
    generated_at = ""
    counts = {}
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("""
            SELECT generated_at, connectors_count, fuses_count, relays_count
            FROM zuken_ps_summaries WHERE ps_code = ? ORDER BY id;
        """, (ps_code,))
        row = cur.fetchone()
        conn.close()
        if row:
            has_summaries = True
            generated_at = row["generated_at"] or ""
            counts = {
                "connectors": row["connectors_count"] or 0,
                "fuses": row["fuses_count"] or 0,
                "relays": row["relays_count"] or 0
            }
    except Exception:
        pass

    ready = all(t["found"] for t in types if t["required"])

    # Stan synchronizacji plików z bazą: pliki usunięte z folderu (manifest) oraz
    # wpisy-sieroty i stare ścieżki w indeksie — czyszczone przy „Przetwórz".
    current_rels = {e[0] for e in entries}
    removed_files = sorted(os.path.basename(r) for r in manifest if r not in current_rels) if entries else []
    orph = _kb_find_orphans(ps_code, folder_path, entries) if entries else {"pdfs": [], "projects": [], "relocated": []}
    orphan_names = sorted({o["filename"] for o in orph["pdfs"]} | {o["filename"] for o in orph["projects"]})
    removed_all = sorted(set(removed_files) | set(orphan_names))
    never_processed = bool(entries) and not has_summaries
    needs_processing = bool(sync_new or sync_changed or removed_all or orph["relocated"] or never_processed)

    required_missing = [t["key"] for t in types if t["required"] and not t["found"]]
    next_steps = []
    if not folder_path or not os.path.isdir(folder_path):
        next_steps.append({"key": "add_files", "params": {}})
    else:
        if required_missing:
            next_steps.append({"key": "upload_required", "params": {"types": required_missing}})
        if needs_processing and (entries or removed_all):
            next_steps.append({"key": "process", "params": {
                "new": len(sync_new), "changed": len(sync_changed), "removed": len(removed_all),
                "relocated": len(orph["relocated"])}})
        if not needs_processing and not required_missing:
            next_steps.append({"key": "done", "params": {}})

    return {
        "ps_code": ps_code,
        "folder_path": folder_path,
        "folder_exists": bool(ps_code) and os.path.isdir(folder_path),
        "types": types,
        "documents": documents,
        "ready": ready,
        "main_schematic": get_main_schematic(ps_code),
        "main_e3s": main_e3s_rel,
        "sync": {
            "new": sync_new,
            "changed": sync_changed,
            "removed": removed_all,
            "relocated": [o["filename"] for o in orph["relocated"]],
            "never_processed": never_processed,
            "required_missing": required_missing,
            "needs_processing": needs_processing
        },
        "next_steps": next_steps,
        "has_summaries": has_summaries,
        "generated_at": generated_at,
        "counts": counts,
        "controller": {
            "settings": get_controller_settings(ps_code),
            "candidates": kb_controller_candidates(ps_code),
            "effective": controller_eff
        }
    }


def sync_ps_knowledge_base(ps_code, lang="pl"):
    """
    Skanuje folder Bazy wiedzy jednego projektu PS (rekurencyjnie — podfoldery
    pełnią rolę kategorii dokumentów) i wykonuje: import list połączeń (XLSX),
    import BOM (XLSX), indeksację schematów PDF oraz indeksację dokumentów
    tekstowych (.txt/.msg/.xlsx). Zwraca listę wyników per plik.
    """
    init_zuken_tables()
    ps_code = str(ps_code or "").strip().upper()
    kb_dir = _kb_dir_for_ps(ps_code)
    if not ps_code or not os.path.isdir(kb_dir):
        return {"status": "error", "message": zsmsg("kbDirMissing", lang, v=kb_dir),
                "message_key": "kbDirMissing", "results": []}

    results = []
    deferred_wires = []  # długości przewodów — po imporcie list połączeń
    entries = list(_kb_iter_files(kb_dir))
    has_wires_src = any(_kb_classify_file(os.path.basename(f)) == "wires"
                        for f, _, _ in entries)
    try:
        for full_path, rel, category in entries:
            if _kb_classify_file(os.path.basename(full_path)) == "wires":
                deferred_wires.append((full_path, rel, category))
            else:
                res = _kb_process_file(full_path, rel, ps_code, category, lang,
                                       has_wire_len_src=has_wires_src)
                _kb_manifest_mark(ps_code, rel, full_path, res)
                results.append(res)
        for full_path, rel, category in deferred_wires:
            res = _kb_process_file(full_path, rel, ps_code, category, lang)
            _kb_manifest_mark(ps_code, rel, full_path, res)
            results.append(res)
    except Exception as e:
        return {"status": "error", "message": str(e), "results": results}

    return {"status": "success", "results": results}


def process_ps_knowledge_base(ps_code, lang="pl"):
    """
    Pełny pipeline po dodaniu plików do Bazy wiedzy projektu PS:
    1) import XLSX (połączenia + BOM), indeksacja PDF i dokumentów (sync_ps_knowledge_base),
    2) generowanie zestawień Asystenta (złącza z pinoutem, bezpieczniki, przekaźniki),
    3) start masowego pobierania brakujących zdjęć komponentów (w tle).
    """
    sync_res = sync_ps_knowledge_base(ps_code, lang=lang)
    if sync_res.get("status") == "error":
        return sync_res
    if not sync_res["results"]:
        return {"status": "error", "message": zsmsg("kbNoFiles", lang),
                "message_key": "kbNoFiles", "message_params": {}, "results": []}

    # Wpisy plików usuniętych z folderu + poprawa starych ścieżek (przed zestawieniami)
    try:
        cleanup = kb_cleanup_orphans(ps_code)
    except Exception as ex:
        cleanup = {"pdfs": [], "projects": [], "relocated": [], "manifest": 0, "error": str(ex)}

    summ = generate_ps_technical_summaries(ps_code, lang=lang)

    # Rozpoznanie sterownika projektu (deklaracja użytkownika lub auto-detekcja)
    ctrl_info = None
    try:
        st = get_controller_settings(ps_code)
        decl = (st.get("controller_type") or "").strip()
        _ct, _cn, _cp = _controller_parsed(ps_code)
        if decl.upper() in ("BRAK", "NONE"):
            ctrl_info = {"status": "none", "name": ""}
        elif _cp:
            ctrl_info = {"status": "ok", "name": _cn, "file": _cp.get("filename", "")}
        elif decl:
            ctrl_info = {"status": "declared", "name": decl,
                         "file": st.get("controller_file", "")}
    except Exception:
        pass

    # Masowe pobieranie zdjęć dla złączy/bezpieczników/przekaźników tego PS —
    # wątek w tle (BATCH_IMAGE_STATE), odpowiedź API nie czeka na zakończenie.
    img_started, img_msg = False, ""
    if summ.get("status") == "success":
        try:
            img_started, img_msg = start_batch_image_download(
                ps_code=ps_code, scope="current_ps", only_missing=True, lang=lang)
        except Exception as ex:
            img_msg = str(ex)

    # Strzałki kierunku przepływu z geometrii schematu (do cache'u w bazie) —
    # wyciągnięcie kosztuje kilka sekund, więc liczymy tu zamiast leniwie
    # przy pierwszym zapytaniu asystenta po aktualizacji schematu
    arrows_n = 0
    try:
        conn_kb = get_db()
        _arow = _ps_fuse_schematic_row(conn_kb.cursor(), ps_code)
        if _arow:
            _apath = resolve_kb_filepath(_arow["filepath"], heal_db=True)
            arrows_n = len(_pdf_schematic_arrowdirs(
                _arow["id"], _apath, _arow["file_mtime"]) or [])
        conn_kb.close()
    except Exception:
        arrows_n = 0

    return {
        "status": "success" if summ.get("status") == "success" else "partial",
        "results": sync_res["results"],
        "cleanup": cleanup,
        "summaries": summ,
        "controller": ctrl_info,
        "images": {"started": img_started, "message": img_msg},
        "message": summ.get("message"),
        "message_key": summ.get("message_key"),
        "message_params": summ.get("message_params") or {}
    }


# ═══════════════════════════════════════════════════════════════════
# SŁOWNIK SKRÓTÓW - WYJAŚNIANIE OZNACZEŃ
# ═══════════════════════════════════════════════════════════════════
def get_glossary_dict():
    """Zwraca słownik skrótów z bazy."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT prefix, category, desc_pl, desc_en FROM zuken_glossary;")
    rows = cur.fetchall()
    conn.close()
    return {r["prefix"]: dict(r) for r in rows}


def explain_device_code(code, glossary_map=None, lang="pl"):
    """
    Rozbija kod aparatu/złącza (np. '=BOX+TWL-X346') na czytelny opis.
    Zwraca słownik z opisem systemu, lokalizacji i typu aparatu.
    """
    if not code:
        return ""
    if glossary_map is None:
        glossary_map = get_glossary_dict()

    desc_key = "desc_pl" if lang == "pl" else "desc_en"
    parts = []
    # Sprawdź system (=)
    m_sys = re.search(r"(=[A-Za-z0-9_]+)", code)
    if m_sys and m_sys.group(1) in glossary_map:
        parts.append(glossary_map[m_sys.group(1)][desc_key])

    # Sprawdź lokalizację (+)
    m_loc = re.search(r"(\+[A-Za-z0-9_]+)", code)
    if m_loc and m_loc.group(1) in glossary_map:
        parts.append(glossary_map[m_loc.group(1)][desc_key])

    # Sprawdź typ aparatu (-)
    m_dev = re.search(r"(-[A-Za-z]+)", code)
    if m_dev:
        # dopasuj najdłuższy pasujący prefiks (np. -FH przed -F)
        dev_prefix = m_dev.group(1)
        found_desc = None
        for k in sorted(glossary_map.keys(), key=lambda x: -len(x)):
            if dev_prefix.startswith(k):
                found_desc = glossary_map[k][desc_key]
                break
        if found_desc:
            parts.append(found_desc)

    # 'de': glossary ma tylko pl/en — opisy tłumaczymy słownikiem terminów
    if lang == "de":
        parts = [translate_term(p, "de") or p for p in parts]

    return " → ".join(parts) if parts else code


# ═══════════════════════════════════════════════════════════════════
# LOKALIZACJA TEKSTÓW SCHEMATU (słownik zuken_translations)
#
# Dane E3 (nazwy sygnałów, funkcje urządzeń, tytuły arkuszy, obwody
# bezpieczników, wyjścia EVPSS, kolory przewodów) są pisane w języku
# projektu — mieszanka DE/EN/PL. Tłumaczenie jest DISPLAY-TIME: walker
# _localize_payload dokłada pola <klucz>_t do odpowiedzi API, oryginały
# zostają (zapytania, aliasy, logika kolorów przewodów działają na nich).
# Edycja słownika: sekcja "Tłumaczenia schematów" w Słownikach (admin),
# dystrybucja przez SYSTEM_TABLES/export_migrations.
# ═══════════════════════════════════════════════════════════════════

_TERMS_CACHE = {"map": None, "rev": None, "expand": None}

_TERM_SPLIT_RE = re.compile(r"([\s_/,;()\[\]{}<>|&!?+:\\\-–—'\"→⇒·.]+)")
_TERM_LETTERS_RE = re.compile(r"[A-Za-zÀ-ž]")
_TERM_ALPHA_RE = re.compile(r"^[A-Za-zÀ-ž]{2,}$")


def _tnorm(s):
    """Normalizacja formy słownikowej: podkreślenia/myślniki -> spacja,
    zwinięcie białych znaków, casefold."""
    s = re.sub(r"[_–—]+", " ", str(s or ""))
    s = re.sub(r"\s+", " ", s).strip()
    return s.casefold()


def _invalidate_terms_cache():
    _TERMS_CACHE["map"] = _TERMS_CACHE["rev"] = _TERMS_CACHE["expand"] = None


def _terms_map(cur=None):
    """{forma_norm: {kind, pl, en, de}} — cache modułowy."""
    if _TERMS_CACHE["map"] is not None:
        return _TERMS_CACHE["map"]
    own = cur is None
    conn = None
    if own:
        conn = get_db()
        cur = conn.cursor()
    m = {}
    try:
        for r in cur.execute("SELECT form, kind, pl, en, de FROM zuken_translations;"):
            m[r["form"]] = {"kind": r["kind"] or "phrase",
                            "pl": r["pl"] or "", "en": r["en"] or "",
                            "de": r["de"] or ""}
    except Exception:
        m = {}
    if own:
        conn.close()
    _TERMS_CACHE["map"] = m
    return m


def _terms_rev(cur=None):
    """Indeks odwrotny: {lang: {norm_target_text}} — rozpoznaje teksty,
    które już SĄ wynikiem tłumaczenia (idempotencja; bez zapychania
    kolejki unknown własnymi tłumaczeniami)."""
    if _TERMS_CACHE["rev"] is not None:
        return _TERMS_CACHE["rev"]
    rev = {"pl": set(), "en": set(), "de": set()}
    for e in _terms_map(cur).values():
        for lg in ("pl", "en", "de"):
            if e.get(lg):
                rev[lg].add(_tnorm(e[lg]))
    _TERMS_CACHE["rev"] = rev
    return rev


def _term_is_code(tok):
    """Token identyfikatorowy (cyfra gdziekolwiek albo <2 znaki):
    KL15, X133, O2.12, GND_X133, #5996, RT94, -F19, 20A — nietłumaczone."""
    return len(tok) < 2 or bool(re.search(r"\d", tok))


_MISS_TLS = threading.local()


def _flush_term_misses(cur, counts):
    """Zapis zbuforowanych nietrafień jedną paczką (zamiast INSERT na każdy token)."""
    if cur is None or not counts:
        return
    try:
        cur.executemany("""
            INSERT INTO zuken_term_unknown (form, count, first_seen, last_seen)
            VALUES (?, ?, datetime('now'), datetime('now'))
            ON CONFLICT(form) DO UPDATE SET
                count = zuken_term_unknown.count + excluded.count, last_seen = datetime('now');
        """, [(f, n) for f, n in counts.items()])
    except Exception:
        pass


def _log_term_misses(cur, forms):
    if cur is None:
        return
    buf = getattr(_MISS_TLS, "buf", None)
    if buf is not None:
        buf.extend(dict.fromkeys(forms))
        return
    for f in dict.fromkeys(forms):
        try:
            cur.execute("""
                INSERT INTO zuken_term_unknown (form, count, first_seen, last_seen)
                VALUES (?, 1, datetime('now'), datetime('now'))
                ON CONFLICT(form) DO UPDATE SET
                    count = zuken_term_unknown.count + 1, last_seen = datetime('now');
            """, (f,))
        except Exception:
            pass


def translate_term(text, lang="pl", cur=None, _tmap=None, _trev=None):
    """Tłumaczy tekst schematu wg słownika zuken_translations.
    1) cała fraza (forma norm), 2) greedy n-gram po tokenach (<=4),
    tokeny z cyfrą/symbole zostają, reszta nietrafiona -> kolejka unknown.
    Zwraca przetłumaczony tekst albo oryginał."""
    if not text or not str(text).strip():
        return text or ""
    if lang not in ("pl", "en", "de"):
        lang = "pl"
    tmap = _tmap if _tmap is not None else _terms_map(cur)
    if not tmap:
        return text
    trev = _trev if _trev is not None else _terms_rev(cur)
    src = str(text).strip()
    norm = _tnorm(src)

    # tekst już jest w docelowym języku (np. przetłumaczony wcześniej
    # w tym pipeline) — zostaw bez logowania
    if norm in trev.get(lang, ()):
        return src

    def _styled(v, like):
        """Styl wielkości liter jak w oryginale: ALL-CAPS -> caps,
        Leading-cap -> cap pierwszej."""
        letters = _TERM_LETTERS_RE.findall(like)
        if len(letters) > 1 and all(c.upper() == c for c in letters):
            return v.upper()
        if like[:1].isupper():
            return v[:1].upper() + v[1:]
        return v

    def _entry_out(entry, like):
        v = (entry.get(lang) or entry.get("en") or entry.get("pl") or "").strip()
        return _styled(v, like) if v else ""

    # 1) cała fraza
    hit = tmap.get(norm)
    if hit:
        if hit["kind"] == "jargon":
            return src
        o = _entry_out(hit, src)
        if o:
            return o

    # 2) tokeny (indeksy parzyste) + separatory (nieparzyste)
    toks = _TERM_SPLIT_RE.split(src)
    out = []
    misses = []
    i = 0
    while i < len(toks):
        tok = toks[i]
        if not tok or _TERM_SPLIT_RE.fullmatch(tok):
            out.append(tok)
            i += 1
            continue
        if _term_is_code(tok):
            out.append(tok)
            i += 1
            continue
        # greedy najdłuższy n-gram (do 4 tokenów, separatory wewn. tylko spacja/_)
        best = None
        for span in (4, 3, 2, 1):
            j = i + (span - 1) * 2
            if j >= len(toks):
                continue
            frag_parts = toks[i:j + 1]
            ok = True
            for k in range(1, len(frag_parts), 2):
                if re.search(r"[^\s_]", frag_parts[k]):
                    ok = False
                    break
            if not ok:
                continue
            frag = "".join(frag_parts)
            fnorm = _tnorm(frag)
            e = tmap.get(fnorm)
            if e is None and fnorm in trev.get(lang, ()):
                e = "TARGET"
            if e:
                best = (j, e, frag)
                break
        if best:
            j, e, frag = best
            if e == "TARGET" or e["kind"] == "jargon":
                out.append(frag)
            else:
                out.append(_entry_out(e, frag) or frag)
            i = j + 1
        else:
            out.append(tok)
            if _TERM_ALPHA_RE.match(tok):
                misses.append(_tnorm(tok))
            i += 1
    # nic nie przetłumaczono tokenowo, a fraza jest sensowna -> całość
    # do kolejki (zamiast każdego słowa osobno)
    if misses:
        phrase_is_alpha = all(
            _TERM_SPLIT_RE.fullmatch(t) or _TERM_ALPHA_RE.match(t)
            for t in toks if t.strip())
        if len(misses) == len([t for t in toks
                               if t.strip() and not _TERM_SPLIT_RE.fullmatch(t)]) \
                and phrase_is_alpha and len(toks) <= 7:
            _log_term_misses(cur, [norm])
        else:
            _log_term_misses(cur, misses)
    return "".join(out)


_LOCALIZE_KEYS = {
    "signal_name", "function", "to_function", "from_function",
    "sheet_title", "circuits", "system_desc", "location_desc",
    "cable_name", "rule", "full_name", "wire_color",
    "desc", "target_desc", "start_desc", "label", "context_info",
}


def _localize_payload(obj, lang="pl", cur=None):
    """Dokłada pola <klucz>_t z tłumaczeniem do znanych pól tekstowych
    w odpowiedzi API (rekurencyjnie po dict/list). Oryginały bez zmian.
    Specjalne: more_signals (lista -> more_signals_t), circuits-dict
    (klucze sygnałów -> circuits_t mapa wyświetlania).
    Wywołane bez kursora otwiera własne połączenie (wrappery API po
    zamknięciu swojego) i commituje wpisy do zuken_term_unknown."""
    if lang not in ("pl", "en", "de"):
        return obj
    own = cur is None
    conn = None
    if own:
        try:
            conn = get_db()
            cur = conn.cursor()
        except Exception:
            cur = None
    tmap = _terms_map(cur)
    if not tmap:
        if conn:
            conn.close()
        return obj
    trev = _terms_rev(cur)
    _prev_buf = getattr(_MISS_TLS, "buf", None)
    _MISS_TLS.buf = []

    def tr(v):
        return translate_term(v, lang, cur=cur, _tmap=tmap, _trev=trev)

    def walk(o, in_conn_meta=False):
        if isinstance(o, list):
            for it in o:
                walk(it, in_conn_meta)
            return
        if not isinstance(o, dict):
            return
        for k, v in list(o.items()):
            if k.endswith("_t"):
                continue
            # opisy/etykiety w conn_meta to teksty katalogowe (artykuły) —
            # wg decyzji zostają oryginalne (EN)
            skip_key = in_conn_meta and k in ("desc", "label", "context_info")
            if k == "circuits" and isinstance(v, dict):
                cmap = {}
                for ck in v:
                    tv = tr(ck)
                    if tv != ck:
                        cmap[ck] = tv
                if cmap:
                    o["circuits_t"] = cmap
                continue
            if k == "more_signals" and isinstance(v, list):
                tl = [tr(x) if isinstance(x, str) else x for x in v]
                if tl != v:
                    o["more_signals_t"] = tl
                continue
            if isinstance(v, str) and v.strip() and k in _LOCALIZE_KEYS and not skip_key:
                nv = tr(v)
                if nv and nv != v:
                    o[k + "_t"] = nv
            elif isinstance(v, (dict, list)):
                walk(v, in_conn_meta or k == "conn_meta")

    try:
        walk(obj)
    finally:
        _buf, _MISS_TLS.buf = _MISS_TLS.buf, _prev_buf
    if _prev_buf is not None:
        _prev_buf.extend(_buf)
    else:
        _cnt = {}
        for _f in _buf:
            _cnt[_f] = _cnt.get(_f, 0) + 1
        _flush_term_misses(cur, _cnt)
    if conn is not None:
        try:
            conn.commit()
        except Exception:
            pass
        conn.close()
    return obj


def _term_token_expand(cur=None):
    """token -> zbiór tokenów wszystkich powiązanych form (fraza słownika
    + jej pl/en/de): służy do trafiania zapytania wpisanego po
    przetłumaczonej nazwie ('centralny zamek' -> VERSORGUNG
    ZENTRALVERRIEGELUNG / CENTRAL LOCKING)."""
    if _TERMS_CACHE["expand"] is not None:
        return _TERMS_CACHE["expand"]
    expand = {}
    for form, e in _terms_map(cur).items():
        if e.get("kind") == "jargon":
            continue
        alltxt = " ".join(x for x in (form, e.get("pl"), e.get("en"),
                                      e.get("de")) if x)
        toks = set(_circuit_tokens(alltxt))
        for t in toks:
            expand.setdefault(t, set()).update(toks)
    _TERMS_CACHE["expand"] = expand
    return expand


# ── CRUD słownika tłumaczeń (edytor w Słownikach; POST/DELETE = admin) ──

def list_terms(q="", missing=False, limit=100, offset=0):
    """Lista wpisów słownika tłumaczeń (edytor). missing=1 -> kolejka
    nietłumaczonych z zuken_term_unknown (najczęstsze najpierw)."""
    init_zuken_tables()
    conn = get_db()
    cur = conn.cursor()
    if missing:
        rows = [{"form": r["form"], "count": r["count"],
                 "last_seen": r["last_seen"]}
                for r in cur.execute("""
                    SELECT form, count, last_seen FROM zuken_term_unknown
                    ORDER BY count DESC, form LIMIT ? OFFSET ?;""",
                    (limit, offset))]
        total = cur.execute("SELECT COUNT(*) FROM zuken_term_unknown;").fetchone()[0]
        conn.close()
        return {"items": rows, "total": total}
    cond, params = "", []
    if q:
        cond = "WHERE form LIKE ? OR sample LIKE ? OR pl LIKE ? OR en LIKE ? OR de LIKE ?"
        like = f"%{q.strip()}%"
        params = [like] * 5
    total = cur.execute(
        f"SELECT COUNT(*) FROM zuken_translations {cond};", params).fetchone()[0]
    rows = [dict(r) for r in cur.execute(f"""
        SELECT form, kind, pl, en, de, sample, source, auto, updated_at
        FROM zuken_translations {cond}
        ORDER BY form LIMIT ? OFFSET ?;""", (*params, limit, offset))]
    conn.close()
    return {"items": rows, "total": total}


def list_unknown_terms():
    """Kolejka nietłumaczonych terminów (auto-zbierana)."""
    return list_terms(missing=True, limit=500)


def upsert_term(data):
    """Zapis wpisu słownika z edytora (admin). forms[] = dodatkowe formy
    źródłowe o tym samym tłumaczeniu (warianty zapisu/inny język
    źródłowy). Wpisy użytkownika -> source='local'."""
    init_zuken_tables()
    pl = (data.get("pl") or "").strip()
    en = (data.get("en") or "").strip()
    de = (data.get("de") or "").strip()
    kind = (data.get("kind") or "phrase").strip() or "phrase"
    forms = []
    for f in ([data.get("form") or ""] + list(data.get("forms") or [])):
        nf = _tnorm(f)
        if nf and nf not in forms:
            forms.append(nf)
    if not forms:
        return {"ok": False, "error": "form required"}
    conn = get_db()
    cur = conn.cursor()
    for nf in forms:
        cur.execute("""
            INSERT INTO zuken_translations (form, kind, pl, en, de, source, auto, updated_at)
            VALUES (?, ?, ?, ?, ?, 'local', 0, datetime('now'))
            ON CONFLICT(form) DO UPDATE SET
                kind = excluded.kind, pl = excluded.pl, en = excluded.en,
                de = excluded.de, source = 'local', auto = 0,
                updated_at = datetime('now');
        """, (nf, kind, pl, en, de))
        cur.execute("DELETE FROM zuken_term_unknown WHERE form = ?;", (nf,))
    conn.commit()
    conn.close()
    _invalidate_terms_cache()
    return {"ok": True, "forms": forms}


def delete_term(form):
    init_zuken_tables()
    nf = _tnorm(form)
    conn = get_db()
    cur = conn.cursor()
    cur.execute("DELETE FROM zuken_translations WHERE form = ?;", (nf,))
    n = cur.rowcount
    conn.commit()
    conn.close()
    _invalidate_terms_cache()
    return {"ok": True, "deleted": n}


# ═══════════════════════════════════════════════════════════════════
# PARSER RAPORTÓW KONFIGURACYJNYCH STEROWNIKA CARNATION GENESIS (EVPSS)
# ═══════════════════════════════════════════════════════════════════
_CONTROLLER_CACHE = {}


def parse_carnation_html(file_path):
    """Parsuje plik raportu konfiguracyjnego Carnation Genesis EVPSS (HTML)."""
    if not os.path.exists(file_path):
        return None

    mtime = os.path.getmtime(file_path)
    if file_path in _CONTROLLER_CACHE and _CONTROLLER_CACHE[file_path].get("_mtime") == mtime:
        return _CONTROLLER_CACHE[file_path]

    try:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()

        info = {
            "_mtime": mtime,
            "filename": os.path.basename(file_path),
            "filepath": file_path,
            "version": "",
            "vehicle": "",
            "outputs": {},
            "inputs": {},
            "notifications": {},
            "rules": []
        }

        # Wersja konfiguracji
        m_ver = re.search(r"Configuration Version:.*?<td>([^<]+)</td>", content, re.DOTALL)
        if m_ver:
            info["version"] = m_ver.group(1).strip()

        # Pojazd
        m_veh = re.search(r"Vehicle:.*?<td>([^<]+)</td>", content, re.DOTALL)
        if m_veh:
            info["vehicle"] = m_veh.group(1).strip()

        # Wyjścia cyfrowe (Output Modules)
        for m in re.finditer(r"<td>(O[1-3]\.[0-9]+:\s*[^<]+)</td>\s*<td>([0-9]+A)", content):
            name = m.group(1).strip()
            current = m.group(2).strip()
            code = name.split(":")[0].strip()
            func_name = name.split(":", 1)[1].strip() if ":" in name else name
            info["outputs"][code] = {
                "code": code,
                "full_name": name,
                "function": func_name,
                "max_current": current
            }

        # Wejścia cyfrowe (Digital Inputs)
        for m in re.finditer(r"<td>([0-9]+)</td><td>(I[1-3]\.[0-9]+:\s*[^<]*)</td>", content):
            num = m.group(1).strip()
            name = m.group(2).strip()
            code = name.split(":")[0].strip()
            func_name = name.split(":", 1)[1].strip() if ":" in name else name
            info["inputs"][code] = {
                "num": num,
                "code": code,
                "full_name": name,
                "function": func_name
            }

        # Komunikaty (Notifications N...)
        for m in re.finditer(r"<td>(N[0-9]+:\s*[^<]+)</td>", content):
            n_full = m.group(1).strip()
            n_code = n_full.split(":")[0].strip()
            n_desc = n_full.split(":", 1)[1].strip() if ":" in n_full else ""
            if n_desc:
                info["notifications"][n_code] = {
                    "code": n_code,
                    "full_name": n_full,
                    "description": n_desc
                }

        # Reguły automatyki (Auto-Functions AF...)
        for m in re.finditer(r"<tr align=[\"']center[\"']><td>([0-9]+)</td><td>(AF[0-9]+:[^<]*)</td>(.*?)</tr>", content, re.DOTALL):
            af_idx = m.group(1).strip()
            af_name = m.group(2).strip()
            body = m.group(3)
            actions = [re.sub(r"<[^>]+>", "", act).strip() for act in re.findall(r"<p>(.*?)</p>", body)]
            info["rules"].append({
                "index": af_idx,
                "name": af_name,
                "actions": actions
            })

        _CONTROLLER_CACHE[file_path] = info
        return info
    except Exception as e:
        print(f"[CARNATION PARSER ERROR] Błąd parsowania {file_path}: {e}")
        return None


def get_controller_settings(ps_code):
    """Ustawienia sterownika dla PS: {'controller_type': 'AUTO'|'BRAK'|nazwa,
    'controller_file': rel path w folderze PS lub ''}."""
    init_zuken_tables()
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT controller_type, controller_file FROM zuken_controller_settings WHERE ps_code = ?",
                    (str(ps_code or "").strip().upper(),))
        row = cur.fetchone()
        conn.close()
        if row:
            return {"controller_type": row[0] or "", "controller_file": row[1] or ""}
    except Exception:
        pass
    return {"controller_type": "", "controller_file": ""}


def set_controller_settings(ps_code, controller_type=None, controller_file=None):
    """Częściowy upsert ustawień sterownika projektu (None = bez zmian)."""
    init_zuken_tables()
    ps = str(ps_code or "").strip().upper()
    if not ps:
        return
    cur_st = get_controller_settings(ps)
    new_type = cur_st["controller_type"] if controller_type is None else str(controller_type or "").strip()
    new_file = cur_st["controller_file"] if controller_file is None else str(controller_file or "").strip()
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO zuken_controller_settings (ps_code, controller_type, controller_file)
        VALUES (?, ?, ?)
        ON CONFLICT(ps_code) DO UPDATE SET
            controller_type = excluded.controller_type,
            controller_file = excluded.controller_file;
    """, (ps, new_type, new_file))
    conn.commit()
    conn.close()


_REWORK_FIELDS = ("title", "description", "connector", "pin_changes",
                  "vehicle_range", "attachment", "status")


def _rework_row_dict(r):
    d = dict(r)
    try:
        d["pin_changes"] = json.loads(d.get("pin_changes") or "[]")
    except Exception:
        d["pin_changes"] = []
    return d


def list_reworks(ps_code=None, status=None):
    """Lista reworków projektu (domyślnie wszystkie statusy, najnowsze pierwsze)."""
    init_zuken_tables()
    conn = get_db()
    cur = conn.cursor()
    cond, params = [], []
    if ps_code:
        cond.append("ps_code = ?")
        params.append(str(ps_code).strip().upper())
    if status:
        cond.append("status = ?")
        params.append(str(status).strip())
    where = ("WHERE " + " AND ".join(cond)) if cond else ""
    cur.execute(f"SELECT * FROM zuken_reworks {where} ORDER BY created_at DESC, id DESC;", params)
    rows = [_rework_row_dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


def create_rework(ps_code, title="", description="", connector="", pin_changes=None,
                  vehicle_range="", attachment="", status="open"):
    """Dodaje rework do projektu. Zwraca dict zapisanego wiersza."""
    init_zuken_tables()
    ps = str(ps_code or "").strip().upper()
    now = datetime.now().isoformat()
    changes = pin_changes if isinstance(pin_changes, list) else []
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO zuken_reworks (ps_code, title, description, connector, pin_changes,
                                   vehicle_range, attachment, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
    """, (ps, str(title or "").strip(), str(description or "").strip(),
          str(connector or "").strip().upper(), json.dumps(changes, ensure_ascii=False),
          str(vehicle_range or "").strip(), str(attachment or "").strip(),
          (str(status or "open").strip() or "open"), now, now))
    rid = cur.lastrowid
    conn.commit()
    cur.execute("SELECT * FROM zuken_reworks WHERE id = ?;", (rid,))
    row = cur.fetchone()
    conn.close()
    return _rework_row_dict(row) if row else {"id": rid}


def update_rework(rework_id, **fields):
    """Częściowa aktualizacja reworka (tylko pola z _REWORK_FIELDS)."""
    init_zuken_tables()
    sets, params = [], []
    for k in _REWORK_FIELDS:
        if k in fields:
            v = fields[k]
            if k == "pin_changes":
                v = json.dumps(v if isinstance(v, list) else [], ensure_ascii=False)
            elif k == "connector":
                v = str(v or "").strip().upper()
            else:
                v = str(v or "").strip()
            sets.append(f"{k} = ?")
            params.append(v)
    if not sets:
        return None
    sets.append("updated_at = ?")
    params.append(datetime.now().isoformat())
    params.append(int(rework_id))
    conn = get_db()
    cur = conn.cursor()
    cur.execute(f"UPDATE zuken_reworks SET {', '.join(sets)} WHERE id = ?;", params)
    conn.commit()
    cur.execute("SELECT * FROM zuken_reworks WHERE id = ?;", (int(rework_id),))
    row = cur.fetchone()
    conn.close()
    return _rework_row_dict(row) if row else None


def delete_rework(rework_id):
    init_zuken_tables()
    conn = get_db()
    cur = conn.cursor()
    cur.execute("DELETE FROM zuken_reworks WHERE id = ?;", (int(rework_id),))
    cur.execute("DELETE FROM zuken_rework_photos WHERE rework_id = ?;", (int(rework_id),))
    conn.commit()
    conn.close()


def get_rework_map(ps_code):
    """Mapa {clean_kod_złącza: [rework, ...]} dla projektu — do badge ⚠️
    w spisie złączy i na diagramach obwodów."""
    out = {}
    for rw in list_reworks(ps_code):
        conn_code = (rw.get("connector") or "").strip()
        if not conn_code:
            continue
        key = (clean_device_code(conn_code) or conn_code).upper()
        out.setdefault(key, []).append(rw)
    return out


def kb_controller_candidates(ps_code):
    """Pliki-kandydaci na raport logiki sterownika (ścieżki względne, HTML/PDF)."""
    base = _kb_dir_for_ps(ps_code)
    if not base or not os.path.isdir(base):
        return []
    out = []
    for full, rel, _cat in _kb_iter_files(base):
        if _cat != KB_MANUAL_SUBDIR and full.lower().endswith((".html", ".htm", ".pdf", ".app", ".docx", ".doc")):
            out.append(rel.replace("\\", "/"))
    return out


def _controller_report_files(ps_code=None):
    """Kandydaci na raport konfiguracyjny sterownika w folderze projektu (HTML/PDF)."""
    base = _kb_dir_for_ps(ps_code) if ps_code else BAZA_WIEDZY_DIR
    if not base or not os.path.isdir(base):
        return []
    out = []
    for full, _rel, _cat in _kb_iter_files(base):
        if _cat != KB_MANUAL_SUBDIR and full.lower().endswith((".html", ".htm", ".pdf", ".app")):
            out.append(full)
    return out


def parse_acetech_pdf(file_path):
    """Parsuje raport konfiguracyjny sterownika Acetech (PDF z mapą I/O).
    Zwraca strukturę zgodną z parse_carnation_html (outputs/inputs/rules)."""
    if not os.path.exists(file_path):
        return None
    mtime = os.path.getmtime(file_path)
    if file_path in _CONTROLLER_CACHE and _CONTROLLER_CACHE[file_path].get("_mtime") == mtime:
        return _CONTROLLER_CACHE[file_path]
    try:
        reader = pypdf.PdfReader(file_path)
        text = "\n".join((pg.extract_text() or "") for pg in reader.pages[:10])
    except Exception as e:
        print(f"[ACETECH PARSER ERROR] Błąd odczytu {file_path}: {e}")
        return None
    if "ACETECH" not in text.upper():
        return None

    info = {
        "_mtime": mtime,
        "filename": os.path.basename(file_path),
        "filepath": file_path,
        "version": "",
        "vehicle": "",
        "outputs": {},
        "inputs": {},
        "notifications": {},
        "rules": []
    }

    m_ver = re.search(r"Unique Number\s*:\s*([0-9A-Za-z]+)", text)
    if m_ver:
        info["version"] = m_ver.group(1).strip()
    m_veh = re.search(r"\b([A-Z]{2}\d{4,})\s+Acetech", text)
    if m_veh:
        info["vehicle"] = m_veh.group(1).strip()

    # Mapa I/O: sekcje '<moduł> - Physical Inputs / Vehicle CAN Inputs / Plug n'
    section = None   # 'in' | 'out'
    module = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        hm = re.match(r"^(.+?)\s*-\s*(Physical Inputs|Vehicle CAN Inputs|Plug\s*\d+)\s*$", line)
        if hm:
            module = re.sub(r"^.*?\bLimit(?=[A-Z])", "", hm.group(1)).strip()
            section = "out" if "Plug" in hm.group(2) else "in"
            continue
        if section == "out":
            om = re.match(r"^O\.(\d+)\s+(.+?)\s+[+\-]\s*(?:(\d+(?:\.\d+)?)\s*A)?\s*-?\s*$", line)
            if om:
                num, func, cur = om.group(1), om.group(2), om.group(3)
                code = f"O.{num}"
                info["outputs"][f"{module}|{code}"] = {
                    "code": code,
                    "full_name": f"{code} {func}",
                    "function": func,
                    "max_current": f"{cur}A" if cur else "",
                    "module": module
                }
        elif section == "in":
            im = re.match(r"^([IV])\.(\d+)\s+(.+?)(?:\s+[+\-])?\s*$", line)
            if im:
                pref, num, func = im.group(1), im.group(2), im.group(3)
                code = f"{pref}.{num}"
                info["inputs"][f"{module}|{code}"] = {
                    "num": num,
                    "code": code,
                    "full_name": f"{code} {func}",
                    "function": func,
                    "module": module
                }

    # Funkcje automatyki: nagłówki 'N.N Tytuł' + opis (Non Panel Switched Function Explanation)
    in_rules = False
    rule = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if "Function Explanation" in line:
            in_rules = True
            continue
        if in_rules and (re.search(r"I/O\s*(List|Map)", line)
                         or re.match(r"^(.+?)\s*-\s*(Physical Inputs|Vehicle CAN Inputs|Plug\s*\d+)\s*$", line)):
            in_rules = False
        if not in_rules:
            continue
        rm = re.match(r"^(\d+\.\d+)\s+([A-Z].{3,60}?)\s*$", line)
        if rm:
            if rule:
                info["rules"].append(rule)
            rule = {"index": rm.group(1), "name": f"{rm.group(1)} {rm.group(2)}", "actions": []}
            continue
        if rule and line and not re.match(r"^Page \d+/\d+", line) and not re.match(r"^[A-Z]{2}\d+ -", line):
            rule["actions"].append(line)
    if rule:
        info["rules"].append(rule)

    _CONTROLLER_CACHE[file_path] = info
    return info


_PANEL_DOCX_CACHE = {}
_PANEL_OUT_GROUP_RE = re.compile(
    r"Moduł\s+(CP20-[\w-]+)\s*,\s*Wtyczka\s*(\d+)\s*:\s*([^;]+)", re.I)


def _docx_table_rows(file_path):
    """Wiersze tabel DOCX jako listy komórek (tekst), przez zipfile+XML."""
    try:
        with zipfile.ZipFile(file_path) as zf:
            xml = zf.read("word/document.xml").decode("utf-8", "ignore")
    except Exception:
        return []
    rows = []
    for tbl in re.findall(r"<w:tbl>.*?</w:tbl>", xml, re.S):
        for tr in re.findall(r"<w:tr\b.*?</w:tr>", tbl, re.S):
            cells = [re.sub(r"\s+", " ", "".join(
                re.findall(r"<w:t[^>]*>([^<]*)</w:t>", tc))).strip()
                for tc in re.findall(r"<w:tc>.*?</w:tc>", tr, re.S)]
            rows.append(cells)
    return rows


def parse_acetech_panel_docx(file_path):
    """Parsuje tabelę funkcji paneli dotykowych Acetech (DOCX).
    Rozpoznaje dokument po nagłówku kolumn z 'Wyjście Acetech'.
    Zwraca {filename, functions:[{nr, function, outputs, outputs_text,
    desc, condition, panel, tab}]} albo None."""
    if not os.path.exists(file_path):
        return None
    mtime = os.path.getmtime(file_path)
    hit = _PANEL_DOCX_CACHE.get(file_path)
    if hit and hit.get("_mtime") == mtime:
        return hit

    rows = _docx_table_rows(file_path)
    # Nagłówek tabeli: komórki z 'Funkcja' i 'Wyjście Acetech'
    if not any(any("acetech" in c.lower() for c in r)
               and any("funkcja" in c.lower() for c in r) for r in rows):
        return None

    info = {"_mtime": mtime, "filename": os.path.basename(file_path),
            "filepath": file_path, "functions": []}
    panel, tab = "", ""
    for r in rows:
        nonempty = [c for c in r if c]
        if len(nonempty) == 1:
            head = nonempty[0]
            if re.match(r"(?i)panel\s+\w", head):
                panel = head
            elif re.match(r"(?i)zakładka\s+\d|zakladka\s+\d|tab\s+\d", head):
                tab = head
            continue
        if not r or not re.match(r"^\d{1,3}$", (r[0] or "").strip()):
            continue
        function = (r[1] if len(r) > 1 else "").strip()
        if not function or function.lower() == "funkcja":
            continue
        outs_text = (r[2] if len(r) > 2 else "").strip()
        desc = (r[3] if len(r) > 3 else "").strip()
        cond = (r[4] if len(r) > 4 else "").strip()
        outs = []
        for mg in _PANEL_OUT_GROUP_RE.finditer(outs_text):
            # segment grupy: 'O.2 Body Blues, O.3 Fr. L''bar Blues, O.15/O.16 Fan A/C'
            for chunk in mg.group(3).split(","):
                cm = re.match(r"^\s*((?:O\.\d+\s*/\s*)*O\.\d+)\s*(.*)$", chunk)
                if not cm:
                    continue
                name = cm.group(2).strip().rstrip(".")
                for code in re.findall(r"O\.(\d+)", cm.group(1)):
                    outs.append({"module": mg.group(1),
                                 "plug": f"Wtyczka {mg.group(2)}",
                                 "code": f"O.{code}", "function": name})
        # kody O.x poza grupami 'Moduł ...: ...' (np. pojedyncze odniesienia)
        if not outs:
            for chunk in outs_text.split(","):
                cm = re.match(r"^\s*((?:O\.\d+\s*/\s*)*O\.\d+)\s*(.*)$", chunk)
                if not cm:
                    continue
                name = cm.group(2).strip().rstrip(".")
                for code in re.findall(r"O\.(\d+)", cm.group(1)):
                    outs.append({"module": "", "plug": "",
                                 "code": f"O.{code}", "function": name})
        info["functions"].append({
            "nr": int(r[0]), "function": function, "outputs": outs,
            "outputs_text": outs_text, "desc": desc, "condition": cond,
            "panel": panel, "tab": tab})

    if not info["functions"]:
        return None
    _PANEL_DOCX_CACHE[file_path] = info
    return info


def _ps_panel_functions(ps_code):
    """Tabele funkcji paneli z plików DOCX w folderze projektu.
    Zwraca [{file, functions}] — niezależne od wyboru pliku logiki."""
    base = _kb_dir_for_ps(ps_code)
    if not base or not os.path.isdir(base):
        return []
    out = []
    for full, rel, cat in _kb_iter_files(base):
        if not full.lower().endswith(".docx"):
            continue
        p = parse_acetech_panel_docx(full)
        if p:
            out.append({"file": rel.replace("\\", "/"),
                        "functions": p["functions"]})
    return out


_CTRL_TYPE_NAMES = {"carnation": "Carnation Genesis EVPSS", "acetech": "Acetech"}


def _controller_parsed(ps_code=None):
    """Wykrywa i parsuje raport sterownika projektu, honorując ustawienia
    użytkownika (zadeklarowany typ / wskazany plik / BRAK).
    Zwraca (typ, nazwa, parsed): 'carnation'|'acetech'|'declared' — parsed
    w formacie parse_carnation_html albo None gdy brak parsowalnego raportu."""
    st = get_controller_settings(ps_code)
    decl = (st.get("controller_type") or "").strip()
    if decl.upper() in ("BRAK", "NONE"):
        return None, "", None
    forced_file = (st.get("controller_file") or "").strip()
    low = decl.lower()
    forced_type = ""
    if "carnation" in low or "evpss" in low or "genesis" in low:
        forced_type = "carnation"
    elif "acetech" in low:
        forced_type = "acetech"

    def _try_file(f, want=""):
        fl = f.lower()
        if want in ("", "carnation") and fl.endswith((".html", ".htm")):
            c = parse_carnation_html(f)
            if c and (c.get("outputs") or c.get("inputs") or c.get("rules")):
                return "carnation", c
        if want in ("", "acetech") and fl.endswith(".pdf"):
            c = parse_acetech_pdf(f)
            if c and (c.get("outputs") or c.get("inputs")):
                return "acetech", c
        return None, None

    if forced_file:
        path = os.path.join(_kb_dir_for_ps(ps_code), forced_file)
        if os.path.exists(path):
            ct, p = _try_file(path, forced_type)
            if p:
                return ct, _CTRL_TYPE_NAMES[ct], p
        # wskazany plik nieparsowalny — honoruj deklarację bez I/O
        name = decl or ("Inomatic" if forced_file.lower().endswith(".app") else "")
        return (forced_type or "declared"), name, None

    best = None
    for f in _controller_report_files(ps_code):
        ct, p = _try_file(f, forced_type)
        if p:
            score = len(p.get("outputs") or {}) + len(p.get("inputs") or {})
            if best is None or score > best[3]:
                best = (ct, _CTRL_TYPE_NAMES[ct], p, score)
    if best:
        return best[0], best[1], best[2]
    return (forced_type or ("declared" if decl else None)), decl or "", None


def _build_carnation_info(parsed, query_text="", lang="pl"):
    """Wyciąga z parsowanego raportu Carnation kontekstowe informacje
    dla podanego zapytania diagnostycznego."""

    q_upper = (query_text or "").upper()
    tokens = re.findall(r"[A-Za-z0-9_]+(?:\.[0-9]+)?", q_upper)

    result = {
        "controller": "Carnation Genesis EVPSS",
        "version": parsed.get("version", ""),
        "filename": parsed.get("filename", ""),
        "vehicle": parsed.get("vehicle", ""),
        "relevant_outputs": [],
        "relevant_inputs": [],
        "controlling_rules": [],
        "audio_messages": [],
        "battery_thresholds": [],
        "diagnostic_summary": ""
    }

    # ═══════════════════════════════════════════════════════════════
    # 1. DOPASOWYWANIE WYJŚĆ CYFROWYCH (OUTPUT MODULES O1.1 - O3.16)
    # ═══════════════════════════════════════════════════════════════
    OUTPUT_KEYWORDS = {
        # Oświetlenie
        "MAP LIGHT": ["O1.3"],
        "MAPA": ["O1.3"],
        "OŚWIETLENIE MAPOWE": ["O1.3"],
        "LIGHTBAR": ["O1.4"],
        "BELKA": ["O1.4"],
        "LOW PWR": ["O1.4"],
        "HEADLAMP": ["O2.2"],
        "DŁUGIE": ["O2.2"],
        "BŁYSK DROGOWYCH": ["O2.2"],
        "GRILLE": ["O2.4"],
        "WING": ["O2.4"],
        "GRILL": ["O2.4"],
        "FRONT BLUES": ["O2.5"],
        "BLUES": ["O2.4", "O2.5", "O2.7", "O2.8", "O2.13"],
        "NIEBIESKIE": ["O2.4", "O2.5", "O2.7", "O2.8", "O2.13"],
        "PUDDLE": ["O2.6"],
        "PROG": ["O2.6"],
        "STOPIEŃ": ["O2.6"],
        "BLAST": ["O2.7"],
        "BODY BLUES": ["O2.8"],
        "BOCZNE NIEBIESKIE": ["O2.8"],
        "REAR REDS": ["O2.11", "O2.16"],
        "CZERWONE": ["O2.11", "O2.16"],
        "REAR BLUES": ["O2.13"],
        "TYLNE NIEBIESKIE": ["O2.13"],
        "AIRPORT": ["O2.14"],
        "LOTNISKOWE": ["O2.14"],
        "SCENE": ["O2.15", "O3.6", "O3.14"],
        "ROBOCZE": ["O2.15", "O3.6", "O3.7", "O3.14", "O3.15"],
        "REAR SCENE": ["O2.15"],
        "SALOON BRIGHT": ["O3.2"],
        "JASNE": ["O3.2"],
        "ŚWIATŁO GŁÓWNE": ["O3.2"],
        "SWIATLO GLOWNE": ["O3.2"],
        "SALOON DIM": ["O3.3"],
        "PRZYCIEMNIONE": ["O3.3"],
        "NOCNE": ["O3.3"],
        "TRAUMA": ["O3.4"],
        "SALOON BLUE": ["O3.4"],
        "LOCKER LIGHT": ["O3.5"],
        "SCHOWEK": ["O3.5"],
        "SCHOWKA": ["O3.5"],
        "LEFT SCENE": ["O3.6"],
        "LEFT ALLEY": ["O3.7"],
        "ALLEY": ["O3.7", "O3.15"],
        "SPOTS": ["O3.12"],
        "SPOT": ["O3.12"],
        "PUNKTY ŚWIETLNE": ["O3.12"],
        "RIGHT SCENE": ["O3.14"],
        "RIGHT ALLEY": ["O3.15"],

        # Gniazda i zasilania
        "GNIAZDO 1": ["O1.11"],
        "GNIAZDKO 1": ["O1.11"],
        "JACK 1": ["O1.11"],
        "JACK SKT 1": ["O1.11"],
        "GNIAZDO 2": ["O2.3"],
        "GNIAZDKO 2": ["O2.3"],
        "JACK 2": ["O2.3"],
        "JACK SKT 2": ["O2.3"],
        "GNIAZDO 3": ["O2.12"],
        "GNIAZDKO 3": ["O2.12"],
        "JACK 3": ["O2.12"],
        "JACK SKT 3": ["O2.12"],
        "GNIAZDO 4": ["O3.16"],
        "GNIAZDKO 4": ["O3.16"],
        "JACK 4": ["O3.16"],
        "JACK SKT 4": ["O3.16"],
        "GNIAZDO": ["O1.11", "O2.3", "O2.12", "O3.16", "O2.10"],
        "GNIAZDKO": ["O1.11", "O2.3", "O2.12", "O3.16", "O2.10"],
        "SOCKET": ["O1.11", "O2.3", "O2.12", "O3.16", "O2.10"],
        "USB": ["O2.10"],
        "ŁADOWARKA": ["O2.10"],
        "POWER LOAD": ["O1.5"],
        "IGN TIMED": ["O1.6"],
        "ZASILANIE CZASOWE": ["O1.6"],

        # Wentylacja, klimatyzacja i ogrzewanie
        "HEATER": ["O1.2"],
        "WEBASTO": ["O1.2"],
        "EBERSPACHER": ["O1.2"],
        "OGRZEWANIE": ["O1.2"],
        "INTAKE": ["O1.7", "O1.16"],
        "NAWIEW": ["O1.7", "O1.16"],
        "EXTRACT": ["O1.8", "O1.15"],
        "WYCIĄG": ["O1.8", "O1.15"],
        "WYCIAG": ["O1.8", "O1.15"],
        "WENTYLATOR": ["O1.7", "O1.8", "O1.15", "O1.16", "O3.10"],
        "FAN": ["O1.7", "O1.8", "O1.15", "O1.16", "O3.10"],
        "FLOOR FAN": ["O3.10"],
        "PODŁOGOWY": ["O3.10"],
        "A/C": ["O1.9"],
        "KLIMATYZACJA": ["O1.9", "O1.10"],
        "CLIMATE": ["O1.10"],

        # Sprzęt medyczny i wyposażenie
        "INKUBATOR": ["O1.1", "O2.1"],
        "INCUBATOR": ["O1.1", "O2.1"],
        "STRYKER": ["O3.1"],
        "NOSZE": ["O3.1"],
        "STRETCHER": ["O3.1"],
        "CORPULS": ["O3.8", "O3.9"],
        "C3": ["O3.8", "O3.9"],
        "DEFIBRYLATOR": ["O3.8"],
        "MONITOR C3": ["O3.9"],
        "LSU": ["O3.11"],
        "SSAK": ["O3.11"],
        "PRZETWORNICA": ["O3.13"],
        "INVERTER": ["O3.13"],
        "230V": ["O3.13"],

        # Interkom pokładowy Wolfelec (zasilanie z wyjścia O1.14)
        "INTERCOM": ["O1.14"],
        "INTERKOM": ["O1.14"],
        "DOMOFON": ["O1.14"],
        "WOLFELEC": ["O1.14"],
        "REVERSE ALARM": ["O1.12"],
        "BRZĘCZYK COFANIA": ["O1.12"],
        "BRZECZYK": ["O1.12"],
        "RWS": ["O1.12"],
        "PARKING SENSOR": ["O1.13"],
        "CZUJNIKI COFANIA": ["O1.13"],
        "CZUJNIKI PARKOWANIA": ["O1.13"],
        "SYRENA": ["O2.9"],
        "SIREN": ["O2.9"]
    }

    matched_output_codes = set()
    for kw, codes in OUTPUT_KEYWORDS.items():
        if kw in q_upper:
            matched_output_codes.update(codes)

    # Bezpośrednie numery wyjść (np. O1.14, O3.2)
    for tok in tokens:
        if re.match(r"^O[1-3]\.[0-9]+$", tok):
            matched_output_codes.add(tok)

    for oc in matched_output_codes:
        if oc in parsed["outputs"]:
            result["relevant_outputs"].append(parsed["outputs"][oc])

    # ═══════════════════════════════════════════════════════════════
    # 2. DOPASOWYWANIE WEJŚĆ Z POJAZDU BAZOWEGO (DIGITAL INPUTS I1.1 - I1.24)
    # ═══════════════════════════════════════════════════════════════
    INPUT_KEYWORDS = {
        "ZAPŁON": ["I1.8"],
        "ZAPLON": ["I1.8"],
        "IGNITION": ["I1.8"],
        "KL15": ["I1.8"],
        "STACYJK": ["I1.8"],
        "D+": ["I1.4"],
        "LADOWAN": ["I1.4"],
        "ŁADOWAN": ["I1.4"],
        "ALTERNATOR": ["I1.4"],
        "WSTECZN": ["I1.5"],
        "REVERSE": ["I1.5"],
        "BIEG WSTECZN": ["I1.5"],
        "RĘCZN": ["I1.9"],
        "RECZN": ["I1.9"],
        "HANDBRAKE": ["I1.9"],
        "NOŻN": ["I1.3"],
        "NOZN": ["I1.3"],
        "FOOTBRAKE": ["I1.3"],
        "HAMULEC": ["I1.3", "I1.9"],
        "DRZWI KABINY": ["I1.13"],
        "CAB DOORS": ["I1.13"],
        "DRZWI SZOFERKI": ["I1.13"],
        "DRZWI TYLNE LEWE": ["I1.17"],
        "DRZWI TYLNE PRAWE": ["I1.18"],
        "DRZWI TYLNE": ["I1.17", "I1.18"],
        "REAR DOOR": ["I1.17", "I1.18"],
        "DRZWI BOCZNE": ["I1.19"],
        "SIDE DOOR": ["I1.19"],
        "PRZESUW": ["I1.19"],
        "WIND": ["I1.7"],
        "TAIL LIFT": ["I1.7"],
        "PRĘDKOŚ": ["I1.15"],
        "PREDKOS": ["I1.15"],
        "SPEED": ["I1.15"],
        "TACHOGRAF": ["I1.15"],
        "V-IMPULS": ["I1.15"],
        "BRZEGOW": ["I1.16"],
        "RETTBOX": ["I1.16"],
        "SHORE LINE": ["I1.16"],
        "SHORELINE": ["I1.16"],
        "PIR": ["I1.6", "I1.11"],
        "RUCHU": ["I1.6", "I1.11"],
        "ECO RUN": ["I1.12"],
        "ECORUN": ["I1.12"],
        "PANIC": ["I1.22"],
        "NAPADOW": ["I1.22"],
        "PAS": ["I1.24"],
        "PASY": ["I1.24"],
        "PASÓW": ["I1.24"],
        "SEATBELT": ["I1.24"],
        "WŁĄCZNIK ŚWIATEŁ PRZEDZIAŁU": ["I1.23"],
        "SALOON LT SW": ["I1.23"]
    }

    matched_input_codes = set()
    for kw, codes in INPUT_KEYWORDS.items():
        if kw in q_upper:
            matched_input_codes.update(codes)

    for tok in tokens:
        if re.match(r"^I[1-3]\.[0-9]+$", tok):
            matched_input_codes.add(tok)

    for ic in matched_input_codes:
        if ic in parsed["inputs"]:
            result["relevant_inputs"].append(parsed["inputs"][ic])

    # ═══════════════════════════════════════════════════════════════
    # 3. WYKRYWANIE POWIĄZANYCH REGUŁ LOGIKI (AF...) I KOMUNIKATÓW (N...)
    # ═══════════════════════════════════════════════════════════════
    all_matched_codes = list(matched_output_codes) + list(matched_input_codes)
    for r in parsed["rules"]:
        actions_txt = " ".join(r["actions"])
        if any(code in actions_txt or code in r["name"] for code in all_matched_codes):
            # Wykryj powiązane powiadomienia
            m_notif = re.search(r"\b(N[0-9]+)\b", actions_txt)
            if m_notif and m_notif.group(1) in parsed["notifications"]:
                result["audio_messages"].append(parsed["notifications"][m_notif.group(1)]["full_name"])

            result["controlling_rules"].append({
                "rule": r["name"],
                "actions": r["actions"][:3]
            })

    # Specyficzne komunikaty głosowe powiązane z głośnikiem Carnation
    is_carnation_speaker = any(k in q_upper for k in ["CARNATION", "EVPSS", "KOMUNIKAT", "OSTRZEŻ", "OSTRZEZ"]) or (
        any(k in q_upper for k in ["GŁOŚNIK", "GLOSNIK", "SPEAKER"]) and not any(k in q_upper for k in ["RADIO", "RADIA", "INTERCOM", "INTERKOM"])
    )
    if is_carnation_speaker:
        voice_keys = ["N26", "N42", "N51", "N24", "N25", "N20", "N21"]
        for vk in voice_keys:
            if vk in parsed["notifications"]:
                fn = parsed["notifications"][vk]["full_name"]
                if fn not in result["audio_messages"]:
                    result["audio_messages"].append(fn)

    # Informacje o akumulatorach i odcięciach (Load Shedding)
    is_battery_query = any(k in q_upper for k in ["AKUMULATOR", "BATERIA", "BATTERY", "NAPIĘCIE", "NAPIECIE", "LOAD SHED", "ODCIĘCIE"])
    if is_battery_query:
        result["battery_thresholds"] = [
            {"name": zsmsg("batAux", lang), "cutoff": zsmsg("cut121", lang)},
            {"name": zsmsg("batChass", lang), "cutoff": zsmsg("cut120", lang)},
            {"name": zsmsg("batComms", lang), "cutoff": zsmsg("cut121", lang)}
        ]

    # ═══════════════════════════════════════════════════════════════
    # 4. SYNTEZA PODSUMOWANIA DIAGNOSTYCZNEGO
    # ═══════════════════════════════════════════════════════════════
    summary_parts = []
    if is_carnation_speaker and not any(k in q_upper for k in ["INTERCOM", "INTERKOM", "RADIO", "RADIA"]):
        summary_parts.append(zsmsg("carnSpk", lang))

    if result["relevant_outputs"]:
        outs_desc = ", ".join(f"{o['code']} ({o['function']}, {o['max_current']})" for o in result["relevant_outputs"][:4])
        summary_parts.append(zsmsg("carnOuts", lang, v=outs_desc))

    if result["relevant_inputs"]:
        ins_desc = ", ".join(f"{i['code']} ({i['function']})" for i in result["relevant_inputs"][:4])
        summary_parts.append(zsmsg("carnIns", lang, v=ins_desc))

    if result["controlling_rules"]:
        rules_desc = ", ".join(r["rule"].split(":")[0] for r in result["controlling_rules"][:3])
        summary_parts.append(zsmsg("carnRules", lang, v=rules_desc))

    if is_battery_query:
        summary_parts.append(zsmsg("carnLoadShed", lang))

    if not summary_parts:
        summary_parts.append(
            zsmsg("carnFull", lang, v=parsed.get("version", "1.81a"), o=len(parsed["outputs"]),
                  i=len(parsed["inputs"]), r=len(parsed["rules"]), n=len(parsed["notifications"]))
        )

    result["diagnostic_summary"] = " ".join(summary_parts)
    return result


def _io_token_score(func_name, q_toks):
    """Punkty dopasowania nazwy funkcji I/O do tokenów zapytania (z synonimami PL/EN)."""
    f_up = (func_name or "").upper()
    if not f_up:
        return 0
    score = 0
    for tk in q_toks:
        variants = {tk} | _CIRCUIT_SYNONYMS.get(tk, set())
        if any(v in f_up for v in variants):
            score += 2 if len(tk) >= 4 else 1
    return score


def _build_acetech_info(parsed, query_text="", lang="pl"):
    """Kontekstowe informacje z raportu Acetech dla zapytania diagnostycznego.
    Dopasowanie generyczne: tokeny zapytania (+synonimy) vs nazwy I/O."""
    q_upper = (query_text or "").upper()
    q_toks = list(dict.fromkeys(_circuit_tokens(query_text)))

    result = {
        "controller": "Acetech",
        "version": parsed.get("version", ""),
        "filename": parsed.get("filename", ""),
        "vehicle": parsed.get("vehicle", ""),
        "relevant_outputs": [],
        "relevant_inputs": [],
        "controlling_rules": [],
        "audio_messages": [],
        "battery_thresholds": [],
        "diagnostic_summary": ""
    }

    def _add_matches(items_dict, dest):
        scored = []
        for item in items_dict.values():
            sc = _io_token_score(item.get("function") or "", q_toks)
            if sc >= 2:
                scored.append((sc, item))
        # słabsze trafienia (np. samo 'Defi' przy 'Defi Bulkhead') odrzucamy
        best = max((sc for sc, _ in scored), default=0)
        scored = [(sc, it) for sc, it in scored if sc >= best - 1]
        for _sc, item in sorted(scored, key=lambda x: -x[0])[:8]:
            if item not in dest:
                dest.append(item)

    _add_matches(parsed.get("outputs") or {}, result["relevant_outputs"])
    _add_matches(parsed.get("inputs") or {}, result["relevant_inputs"])

    # Bezpośrednie kody: O.15 / I.5 / V.8 (dowolny moduł) oraz O2.15 (CP20-O2 O.15)
    for tok in re.findall(r"[A-Z]{1,3}\.?[0-9]+(?:\.[0-9]+)?", q_upper):
        m_mod = re.match(r"^O([1-3])\.(\d+)$", tok)
        m_io = re.match(r"^([OIV])\.(\d+)$", tok)
        if m_mod:
            want_mod, want_code = f"CP20-O{m_mod.group(1)}", f"O.{m_mod.group(2)}"
            for it in (parsed.get("outputs") or {}).values():
                if it.get("code") == want_code and (it.get("module") or "").startswith(want_mod):
                    if it not in result["relevant_outputs"]:
                        result["relevant_outputs"].append(it)
        elif m_io:
            want_code = f"{m_io.group(1)}.{m_io.group(2)}"
            src = parsed.get("outputs") if m_io.group(1) == "O" else parsed.get("inputs")
            dest = result["relevant_outputs"] if m_io.group(1) == "O" else result["relevant_inputs"]
            for it in (src or {}).values():
                if it.get("code") == want_code and it not in dest:
                    dest.append(it)

    # Reguły automatyki (np. Low Power Mode) dopasowane do zapytania
    for r in parsed.get("rules") or []:
        txt = f"{r.get('name') or ''} {' '.join(r.get('actions') or [])}"
        if _io_token_score(txt, q_toks) >= 2:
            result["controlling_rules"].append({
                "rule": r.get("name") or "",
                "actions": (r.get("actions") or [])[:3]
            })

    # Progi baterii z opisów funkcji (np. '< 6 volts' → pełne odcięcie)
    is_battery_query = any(k in q_upper for k in ["AKUMULATOR", "BATERIA", "BATTERY", "NAPIĘCIE", "NAPIECIE", "LOW POWER", "ODCIĘCIE", "ODCIECIE"])
    if is_battery_query:
        rules_txt = " ".join((r.get("name") or "") + " " + " ".join(r.get("actions") or [])
                             for r in parsed.get("rules") or [])
        for b in dict.fromkeys(re.findall(r"<\s*\d+(?:\.\d+)?\s*volts?", rules_txt, re.I)):
            result["battery_thresholds"].append({
                "name": zsmsg("batAux", lang),
                "cutoff": b.upper().replace("VOLTS", "V").replace(" ", "")
            })

    # Podsumowanie
    parts = []
    if result["relevant_outputs"]:
        outs_desc = ", ".join(
            f"{o['code']} ({o['function']}{', ' + o['max_current'] if o.get('max_current') else ''})"
            for o in result["relevant_outputs"][:4])
        parts.append(zsmsg("carnOuts", lang, v=outs_desc))
    if result["relevant_inputs"]:
        ins_desc = ", ".join(f"{i['code']} ({i['function']})" for i in result["relevant_inputs"][:4])
        parts.append(zsmsg("carnIns", lang, v=ins_desc))
    if result["controlling_rules"]:
        rules_desc = ", ".join(r["rule"][:40] for r in result["controlling_rules"][:3])
        parts.append(zsmsg("carnRules", lang, v=rules_desc))
    if not parts:
        modules = {((o.get("module") or "").split(" - ")[0]) for o in (parsed.get("outputs") or {}).values()}
        parts.append(zsmsg("acetechFull", lang, v=parsed.get("version", ""),
                           o=len(parsed.get("outputs") or {}), om=len(modules),
                           i=len(parsed.get("inputs") or {}), r=len(parsed.get("rules") or [])))
    result["diagnostic_summary"] = " ".join(parts)
    return result


def _panel_function_matches(ps_code, query_text, info):
    """Funkcje paneli dotykowych pasujące do zapytania — po słowach kluczowych
    nazwy/opisu oraz po wyjściach pokrywających się z trafionymi wyjściami raportu."""
    q_toks = list(dict.fromkeys(_circuit_tokens(query_text)))
    rel_codes = {f"{(o.get('module') or '').split(' ')[0]}|{o.get('code') or ''}"
                 for o in (info or {}).get("relevant_outputs") or []}
    out = []
    for doc in _ps_panel_functions(ps_code):
        for fn in doc["functions"]:
            # nazwa funkcji liczy podwójnie, opis jako kontekst
            sc = (2 * _io_token_score(fn.get("function") or "", q_toks)
                  + _io_token_score(fn.get("desc") or "", q_toks))
            for po in fn.get("outputs") or []:
                if any(po["code"] == rc.split("|", 1)[1]
                       and (not po.get("module") or rc.startswith(po["module"]))
                       for rc in rel_codes):
                    sc += 3
            if sc >= 2:
                out.append({**fn, "file": doc["file"], "score": sc})
    out.sort(key=lambda f: -f["score"])
    return out[:6]


def _get_controller_diagnostic_info_impl(ps_code=None, query_text="", lang="pl"):
    """Wykrywa raport sterownika w folderze projektu (Carnation HTML,
    Acetech PDF, ...) i zwraca kontekstowe informacje dla zapytania.
    Dla zadeklarowanego, lecz nieparsowanego typu (np. Inomatic) zwraca
    kartę informacyjną z nazwą i plikiem."""
    ctype, cname, parsed = _controller_parsed(ps_code)
    if parsed:
        info = None
        if ctype == "carnation":
            info = _build_carnation_info(parsed, query_text, lang)
        elif ctype == "acetech":
            info = _build_acetech_info(parsed, query_text, lang)
        if info is not None:
            panels = _panel_function_matches(ps_code, query_text, info)
            if panels:
                info["panel_functions"] = panels
                info["panel_file"] = ", ".join(
                    sorted({p.get("file") or "" for p in panels if p.get("file")}))
            return info
        return None
    st = get_controller_settings(ps_code)
    decl = (st.get("controller_type") or "").strip()
    fn = (st.get("controller_file") or "").strip()
    if not decl and fn.lower().endswith(".app"):
        decl = "Inomatic"  # plik aplikacji Inomatic — typ nieparsowany, ale rozpoznawany
    if decl and decl.upper() not in ("AUTO", "BRAK", "NONE"):
        decl_info = {
            "controller": decl,
            "version": "",
            "filename": fn,
            "vehicle": str(ps_code or ""),
            "relevant_outputs": [],
            "relevant_inputs": [],
            "controlling_rules": [],
            "audio_messages": [],
            "battery_thresholds": [],
            "diagnostic_summary": zsmsg("ctrlDeclared", lang, n=decl, f=fn or "—")
        }
        panels = _panel_function_matches(ps_code, query_text, decl_info)
        if panels:
            decl_info["panel_functions"] = panels
            decl_info["panel_file"] = ", ".join(
                sorted({p.get("file") or "" for p in panels if p.get("file")}))
        return decl_info
    return None


# ═══════════════════════════════════════════════════════════════════
# SILNIK DIAGNOSTYCZNY (LOCAL SMART DIAGNOSTICS ENGINE)
# ═══════════════════════════════════════════════════════════════════
def _client_key(name):
    """Skrócony klucz klienta do porównań — odpowiednik getClientShortName() z UI."""
    s = str(name or "").strip().upper()
    if not s:
        return ""
    for sep in (" - ", " – ", " — ", ": "):
        if sep in s:
            return s.split(sep)[0].strip()
    m = re.search(r"\(([^)]+)\)", s)
    if m and len(m.group(1).strip()) <= 6:
        return m.group(1).strip()
    return s


def _clients_match(a, b):
    """Porównanie nazw klientów po skróconych kluczach ('LAS' ~ 'LAS - London...')."""
    ka, kb = _client_key(a), _client_key(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    return len(ka) >= 3 and len(kb) >= 3 and (ka in kb or kb in ka)


def _projekty_dict(cur):
    """Słownik projektów z tabeli lists (PS -> {klient, model, ...}), klucze w upper."""
    try:
        row = cur.execute("SELECT value FROM lists WHERE key = 'lists'").fetchone()
        if not row:
            return {}
        data = json.loads(row["value"])
        proj = data.get("projekty") or {}
        return {str(k).strip().upper(): v for k, v in proj.items() if isinstance(v, dict)}
    except Exception:
        return {}


def _resolve_client_for_ps(cur, ps_code, client_param):
    """Klient przypisany do PS: param > słownik projektów > zuken_ps_summaries > zuken_projects."""
    if client_param:
        return str(client_param).strip()
    ps = str(ps_code or "").strip().upper()
    if not ps:
        return None
    meta = _projekty_dict(cur).get(ps)
    if meta and meta.get("klient"):
        return str(meta["klient"]).strip()
    try:
        row = cur.execute(
            "SELECT client FROM zuken_ps_summaries WHERE UPPER(ps_code) = ? AND client IS NOT NULL AND client != '' LIMIT 1",
            (ps,)).fetchone()
        if row and row["client"]:
            return str(row["client"]).strip()
    except Exception:
        pass
    try:
        for r in cur.execute(
                "SELECT client, ps_codes, project_name FROM zuken_projects WHERE client IS NOT NULL AND client != ''"):
            codes = (r["ps_codes"] or "").upper()
            pname = (r["project_name"] or "").upper()
            if ps in codes or ps in pname:
                return str(r["client"]).strip()
    except Exception:
        pass
    return None


def find_matching_projects(ps_code=None, client=None):
    """Zwraca listę projektów Zukena pasujących do podanego PS lub klienta."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM zuken_projects ORDER BY revision_date DESC, id DESC;")
    all_projs = [dict(r) for r in cur.fetchall()]

    if not all_projs:
        conn.close()
        return []

    matched = []
    # 1. Dopasowanie po PS — manifest folderu KB rozumie też pliki projektu
    # bazowego (PS012055 w folderze PS012056). Brak trafienia dla jawnego PS
    # musi zostać pusty: fallback do wszystkich projektów mieszał obce wiązki.
    if ps_code:
        matched = _ps_project_rows(cur, ps_code)

    # 2. Dopasowanie po Kliencie
    if not matched and client:
        cl_clean = str(client).strip().upper()
        for p in all_projs:
            p_cl = (p.get("client") or "").upper()
            if any(k in cl_clean for k in ["EOE", "EAST OF ENGLAND"]) and "EOE" in p_cl:
                matched.append(p)
            elif any(k in cl_clean for k in ["LAS", "LONDON"]) and "LAS" in p_cl:
                matched.append(p)
    conn.close()

    # Tryb bez wybranego projektu zachowuje dotychczasowe „wszystkie”;
    # dla jawnego PS/klienta brak trafienia jest bezpieczniejszy niż zgadywanie.
    if matched or ps_code or client:
        return matched
    return all_projs


def format_wire_length(val, lang="pl"):
    """
    Formatuje długość przewodu w mm do czytelnego formatu (m i mm/cm)
    wraz z podpowiedzią lokalizacyjną (np. krótka zworka vs wiązka wzdłużna pojazdu).
    """
    if not val:
        return ""
    try:
        val_clean = str(val).replace(",", ".").strip()
        num = float(val_clean)
        if num <= 0:
            return ""
        if num >= 1000:
            meters = num / 1000.0
            mm_int = int(round(num))
            hint = zsmsg("wireLong", lang) if meters >= 3.0 else zsmsg("wireMid", lang)
            return f"{meters:.2f} m ({mm_int} mm) • {hint}"
        elif num >= 100:
            cm = num / 10.0
            mm_int = int(round(num))
            return f"{cm:.0f} cm ({mm_int} mm) • " + zsmsg("wireLocal", lang)
        else:
            mm_int = int(round(num))
            return f"{mm_int} mm • " + zsmsg("wireShort", lang)
    except Exception:
        return str(val)


def _diagnose_defect_impl(element="", typ="", opisProblem="", ps_code=None, client=None, vin=None, record_id=None, solution_id=None, lang="pl"):
    """
    Główna funkcja diagnostyczna:
    - Analizuje opis usterki oraz powiązane warianty naprawy (solutions),
    - Odnajduje właściwy schemat i powiązane obwody w tabeli Zuken,
    - Buduje trasę przewodów i wskazuje punkty pomiarowe (złącza, piny, kolory kabli),
    - Porównuje rewizje schematów dla danej serii (np. zmiany wiązki w trakcie produkcji!),
    - Przeszukuje historię napraw pod kątem sprawdzonych rozwiązań,
    - Wyjaśnia kody techniczne aparatów za pomocą słownika.
    """
    init_zuken_tables()
    glossary_map = get_glossary_dict()

    conn = get_db()
    cur = conn.cursor()

    # ═══════════════════════════════════════════════════════════════
    # POBRANIE WARIANTÓW ROZWIĄZAŃ DLA TEJ USTERKI (JEŚLI ISTNIEJĄ)
    # ═══════════════════════════════════════════════════════════════
    current_record_solutions = []
    focused_solution = None

    if record_id:
        cur.execute("""
            SELECT id, record_id, numer, tytul, opis, created_by, created, tytul_en, opis_en, tytul_de, opis_de
            FROM solutions
            WHERE record_id = ?
            ORDER BY numer ASC;
        """, (record_id,))
        current_record_solutions = [dict(r) for r in cur.fetchall()]
        if solution_id:
            focused_solution = next((s for s in current_record_solutions if str(s.get("id")) == str(solution_id)), None)

    # Ekstrakcja symboli i złączy ze wszystkich wariantów bieżącej usterki
    variant_symbols = set()
    variant_phrases = []
    sols_to_extract = [focused_solution] if focused_solution else current_record_solutions
    for sol in sols_to_extract:
        s_text = f"{sol.get('tytul', '')} {sol.get('opis', '')}"
        found_s = re.findall(r"\b(?:[XFKM]-?[0-9]{1,4}[A-Z]?|X[0-9]{2,4}|FH[0-9]+|RT[0-9]+|[=+\-][A-Z0-9_\+\-]+)\b", s_text.upper())
        for s in found_s:
            clean_s = s.lstrip("-+=:")
            if len(clean_s) >= 2:
                variant_symbols.add(clean_s)
                variant_symbols.add(s)
        for ph in ["EXTERNAL SENSOR", "MARKER LIGHT", "SIDELIGHT RH", "SIDELIGHT LH", "SIDELIGHT", "TEMPERATURA", "CZUJNIK", "EBERSPACHER", "HVAC", "FRONT BLUES"]:
            if ph in s_text.upper() and ph not in variant_phrases:
                variant_phrases.append(ph)

    # Wybór projektów Zukena
    candidate_projects = find_matching_projects(ps_code, client)
    if not candidate_projects:
        # Uruchom synchronizację jeśli pusto
        sync_all_knowledge_base(lang=lang)
        candidate_projects = find_matching_projects(ps_code, client)

    # Ekstrakcja słów kluczowych do zapytań (z uwzględnieniem wariantu)
    base_search = f"{element} {typ} {opisProblem}".strip()
    if focused_solution:
        search_text = f"{element} {focused_solution.get('tytul', '')} {focused_solution.get('opis', '')}".strip()
    elif current_record_solutions:
        combined_sols = " ".join(f"{s.get('tytul', '')} {s.get('opis', '')}" for s in current_record_solutions)
        search_text = f"{base_search} {combined_sols}".strip()
    else:
        search_text = base_search

    tokens = re.findall(r"[A-Za-z0-9ĄĆĘŁŃÓŚŹŻ_\-\.\:\+]+", search_text.upper())
    for vs in variant_symbols:
        clean_vs = vs.lstrip("-+=:")
        if clean_vs not in tokens:
            tokens.append(clean_vs)

    # Urządzenia obwodu: kody z zapytania obecne w wiązce oraz odbiorniki
    # rozpoznane po funkcji BOM ('gniazdo 7/12V' -> X192 -> X193/X194).
    # Ich sygnały zasilają kontekst sterownika zamiast luźnych słów zapytania.
    circuit_sig_names = []
    r_conn_ids, r_bom_ids = _ps_project_ids(cur, ps_code) if ps_code else ([], [])
    if r_conn_ids:
        ph = ",".join("?" for _ in r_conn_ids)
        wired = {}
        for r in cur.execute(f"""
            SELECT from_device FROM zuken_connections WHERE project_id IN ({ph})
            UNION SELECT to_device FROM zuken_connections WHERE project_id IN ({ph});
        """, r_conn_ids * 2):
            if r[0]:
                wired.setdefault((clean_device_code(r[0]) or r[0]).upper(), set()).add(r[0])
        r_devs = [c for c in dict.fromkeys((clean_device_code(t.split(":")[0]) or t).upper()
                                           for t in tokens) if c in wired]
        if not r_devs:
            f_hits, r_devs = _match_devices_by_function(
                element or base_search, _device_function_map(cur, r_bom_ids), wired)
            if r_devs:
                variant_symbols.update(c for c, _ in f_hits)
                variant_symbols.update(r_devs)
        full = [d for c in r_devs for d in wired[c]]
        if full:
            fph = ",".join("?" for _ in full)
            circuit_sig_names = [r[0] for r in cur.execute(f"""
                SELECT DISTINCT TRIM(signal_name) FROM zuken_connections
                WHERE project_id IN ({ph}) AND COALESCE(TRIM(signal_name), '') != ''
                  AND (from_device IN ({fph}) OR to_device IN ({fph})) ORDER BY 1;
            """, r_conn_ids + full + full)]
    
    # Słowa kluczowe i mapowania na sygnały/aparaty Zuken
    SIGNAL_SYNONYMS = {
        "12V": ["12V", "12 V", "SOCKET"],
        "GNIAZDO": ["SOCKET", "12V"],
        "RUN": ["RUN", "ECORUN", "RUN LOCK"],
        "LOCK": ["RUN", "ECORUN", "RUN LOCK"],
        "ORTUS": ["ORTUS", "-A", "COMMS", "RFID"],
        "RFID": ["RFID", "ORTUS"],
        "WENTYLATOR": ["FAN", "SCAVENGING", "HVAC"],
        "HVAC": ["HVAC", "FAN", "HEATER"],
        "NIEBIESKA": ["BLUES", "FRONBLITZERS", "FRONT BLUES"],
        "WING": ["WING", "BLUES"],
        "GRILLE": ["FRONBLITZERS", "BLUES"],
        "OŚWIETLENIE": ["LIGHT", "BLUES", "LED"],
        "OSWIETLENIE": ["LIGHT", "BLUES", "LED"],
        "ŚWIATŁA": ["LIGHT", "BLUES", "CENTRAL LOCKING", "WARNING", "STEP LIGHT"],
        "SWIATLA": ["LIGHT", "BLUES", "CENTRAL LOCKING", "WARNING", "STEP LIGHT"],
        "ANTYKOLIZYJNE": ["CENTRAL LOCKING", "DOOR", "DIODE", "X245", "X246", "X248", "BLUES", "WARNING", "LIGHT", "STEP LIGHT"],
        "ANTYKOLIZYJNA": ["CENTRAL LOCKING", "DOOR", "DIODE", "X245", "X246", "X248", "BLUES", "WARNING", "LIGHT", "STEP LIGHT"],
        "ANTYKOLIZYJNYCH": ["CENTRAL LOCKING", "DOOR", "DIODE", "X245", "X246", "X248", "BLUES", "WARNING", "LIGHT", "STEP LIGHT"],
        "KOLIZYJNE": ["CENTRAL LOCKING", "DOOR", "DIODE", "BLUES", "WARNING"],
        "KRAŃCÓWKA": ["DOOR SWITCH", "SWITCH", "DOOR", "DPR", "DPL", "DRR", "DRL", "CENTRAL LOCKING"],
        "KRANCOWKA": ["DOOR SWITCH", "SWITCH", "DOOR", "DPR", "DPL", "DRR", "DRL", "CENTRAL LOCKING"],
        "KRAŃCÓWKI": ["DOOR SWITCH", "SWITCH", "DOOR", "DPR", "DPL", "DRR", "DRL", "CENTRAL LOCKING"],
        "KRANCOWKI": ["DOOR SWITCH", "SWITCH", "DOOR", "DPR", "DPL", "DRR", "DRL", "CENTRAL LOCKING"],
        "DIODA": ["DIODE", "X245", "X246", "X248"],
        "DIODY": ["DIODE", "X245", "X246", "X248"],
        "OSTRZEGAWCZE": ["WARNING", "BLUES", "BEACON", "LIGHT"],
        "STOPNIA": ["STEP LIGHT", "STEP", "DOOR"],
        "STOPNIE": ["STEP LIGHT", "STEP", "DOOR"],
        "SCHOWKA": ["LOCKER LIGHT", "LOCKER"],
        "SCHOWEK": ["LOCKER LIGHT", "LOCKER"],
        "DRZWI": ["DOOR", "DPR", "DPL", "DRR", "DRL", "CENTRAL LOCKING"],
        "DOOR": ["DOOR", "DPR", "DPL", "CENTRAL LOCKING"],
        "KFG": ["KFG", "-A15", "BSI"],
        "BSI": ["BSI", "CAB FEED", "KL 15"],
        "KAMERA": ["CAM", "CAMERA", "MONITOR"],
        "MONITOR": ["MONITOR", "DISPLAY", "CAM"],
        "REJESTRATOR": ["RECORDER", "CCTV", "CAM"],
        "EXTERNAL": ["EXTERNAL SENSOR", "X179", "HVAC"],
        "SENSOR": ["EXTERNAL SENSOR", "X179", "HVAC"],
        "MARKER": ["MARKER LIGHT", "SIDELIGHT", "X175"],
        "SIDELIGHT": ["MARKER LIGHT", "SIDELIGHT", "X175"],
        "CZUJNIK": ["EXTERNAL SENSOR", "X179", "HVAC", "SENSOR"],
        "TEMPERATURY": ["EXTERNAL SENSOR", "X179", "HVAC", "TEMP"],
        "TEMPERATURA": ["EXTERNAL SENSOR", "X179", "HVAC", "TEMP"],
        "EBERSPACHER": ["HVAC", "HEATER", "47 =BOX"],
        "GŁOŚNIK": ["SPEAKER", "LAUTSPRECHER"],
        "GLOSNIK": ["SPEAKER", "LAUTSPRECHER"],
        "GŁOŚNIKA": ["SPEAKER", "LAUTSPRECHER"],
        "GLOSNIKA": ["SPEAKER", "LAUTSPRECHER"],
        "GŁOŚNIKI": ["SPEAKER", "LAUTSPRECHER"],
        "GLOSNIKI": ["SPEAKER", "LAUTSPRECHER"],
        "SPEAKER": ["SPEAKER", "LAUTSPRECHER"],
        "SPEAKERS": ["SPEAKER", "LAUTSPRECHER"],
        "LAUTSPRECHER": ["SPEAKER"],
        "LT": ["LT", "LT-CAB", "LT CAB +", "LT CAB -", "LT SALOON"],
        "AUDIO": ["SPEAKER", "RADIO", "INTERCOM"],
        "INTERCOM": ["INTERCOM", "MID", "X45", "X49", "X39", "X40", "A101", "1612", "1613", "264", "267", "O1.14"],
        "INTERKOM": ["INTERCOM", "MID", "X45", "X49", "X39", "X40", "A101", "1612", "1613", "264", "267", "O1.14"],
        "TRENNWAND": ["TWM", "TWL", "TWR", "X296", "X292", "X10", "X11", "X43"],
        "GRODZIOWA": ["TWM", "TWL", "TWR", "X296", "X292", "X10", "X11", "X43"],
        "ŚCIANKA": ["TWM", "TWL", "TWR", "X296", "X292", "X10", "X11", "X43"],
        "X244": ["X244", "SPEAKER CARNATION", "LT CAB", "304_1"],
        "X258": ["X258", "Speaker Carnation", "LT SALOON", "472", "473"],
        "X45": ["X45", "SPEAKER INTERCOM CAB", "1612", "1613"],
        "X49": ["X49", "SPEAKER INTERCOM BOX", "264", "267"],
        "X239": ["X239", "SPEAKER LEFT", "300", "302", "304"],
        "X240": ["X240", "SPEAKER RIGHT", "298", "296", "305"],
        "X238": ["X238", "RADIO VOLUME", "306"],
        "A294": ["A294", "X244", "SPEAKER CARNATION", "LT CAB"],
        "X292": ["X292", "X296", "TWM", "BOX-CAB INTERFACE"],
        "X296": ["X296", "X292", "TWM", "BOX-CAB INTERFACE"],
        "X10": ["X10", "TWL", "LT CAB", "LT SALOON"],
        "CARNATION": ["CARNATION", "A15", "SPEAKER CARNATION", "LT CAB", "LT SALOON", "X244", "X258", "304_1", "472", "473"],
        "RADIO": ["ENTERTAIMENT RADIO", "RADIO", "SPEAKER LEFT", "SPEAKER RIGHT", "X239", "X240", "X238", "X305", "QC5", "QC6", "QC7", "QC8", "304", "305", "306"],
        "RADIA": ["ENTERTAIMENT RADIO", "RADIO", "SPEAKER LEFT", "SPEAKER RIGHT", "X239", "X240", "X238", "X305", "QC5", "QC6", "QC7", "QC8", "304", "305", "306"],
        "RADIOWE": ["ENTERTAIMENT RADIO", "RADIO", "SPEAKER LEFT", "SPEAKER RIGHT", "X239", "X240", "X238", "X305", "QC5", "QC6", "QC7", "QC8", "304", "305", "306"],
        "LEWY": ["SPEAKER LEFT", "Speaker LEFT 1", "Speaker LEFT 2", "X239", "QC5", "QC6", "300", "302"],
        "PRAWY": ["SPEAKER RIGHT", "Speaker RIGHT 1", "Speaker RIGHT 2", "X240", "QC7", "QC8", "298", "296"]
    }

    conn = get_db()
    cur = conn.cursor()

    # ═══════════════════════════════════════════════════════════════
    # HISTORIA NAPRAW I DOKUMENTY (Wyszukiwanie kontekstowe w bazie)
    # ═══════════════════════════════════════════════════════════════
    history_solutions = []
    st_upper = search_text.upper()
    is_carnation_query = any(k in st_upper for k in ["CARNATION", "EVPSS", "KOMUNIKAT", "OSTRZEŻ", "OSTRZEZ"])
    is_intercom_query = any(k in st_upper for k in ["INTERCOM", "INTERKOM", "DOMOFON", "WOLFELEC"])
    is_radio_query = any(k in st_upper for k in ["RADIO", "RADIA", "RADIOW", "LEWY", "PRAWY", "LEFT", "RIGHT", "BALANS"])

    if is_carnation_query:
        hist_sql = """
            SELECT r.id as record_id, r.projekt, r.klient, r.element, r.opisProblem, s.id as solution_id, s.tytul, s.opis, s.created_by
            FROM records r
            JOIN solutions s ON s.record_id = r.id
            WHERE (r.element LIKE '%carnation%' OR r.opisProblem LIKE '%carnation%' OR s.tytul LIKE '%carnation%' OR s.opis LIKE '%carnation%' OR s.tytul LIKE '%X258%')
            ORDER BY r.created DESC
            LIMIT 60;
        """
        cur.execute(hist_sql)
    elif is_intercom_query:
        hist_sql = """
            SELECT r.id as record_id, r.projekt, r.klient, r.element, r.opisProblem, s.id as solution_id, s.tytul, s.opis, s.created_by
            FROM records r
            JOIN solutions s ON s.record_id = r.id
            WHERE (r.element LIKE '%interkom%' OR r.opisProblem LIKE '%interkom%' OR r.element LIKE '%intercom%' OR s.tytul LIKE '%interkom%')
            ORDER BY r.created DESC
            LIMIT 60;
        """
        cur.execute(hist_sql)
    elif is_radio_query:
        hist_sql = """
            SELECT r.id as record_id, r.projekt, r.klient, r.element, r.opisProblem, s.id as solution_id, s.tytul, s.opis, s.created_by
            FROM records r
            JOIN solutions s ON s.record_id = r.id
            WHERE (r.element LIKE '%radi%' OR r.opisProblem LIKE '%radi%' OR s.tytul LIKE '%radi%' OR s.tytul LIKE '%głośnik%')
            ORDER BY r.created DESC
            LIMIT 60;
        """
        cur.execute(hist_sql)
    else:
        hist_sql = """
            SELECT r.id as record_id, r.projekt, r.klient, r.element, r.opisProblem, s.id as solution_id, s.tytul, s.opis, s.created_by
            FROM records r
            JOIN solutions s ON s.record_id = r.id
            WHERE r.element LIKE ? OR r.opisProblem LIKE ? OR r.typ LIKE ?
            ORDER BY r.created DESC
            LIMIT 60;
        """
        sample_q = f"%{element}%" if element else (f"%{tokens[0]}%" if tokens else "%")
        cur.execute(hist_sql, (sample_q, sample_q, sample_q))

    for r in cur.fetchall():
        history_solutions.append(dict(r))

    # Priorytetyzacja powiązanych usterek:
    # scope 0 = ten sam projekt PS, 1 = ten sam klient, 2 = pozostałe projekty.
    # SQL zwraca po dacie DESC, sort() jest stabilny — kolejność w grupach zostaje.
    target_ps = (ps_code or "").strip().upper()
    ps_to_client = {k: str(v.get("klient") or "") for k, v in _projekty_dict(cur).items()}
    target_client = _resolve_client_for_ps(cur, ps_code, client)
    for h in history_solutions:
        h_ps = (h.get("projekt") or "").strip().upper()
        h_client = h.get("klient") or ps_to_client.get(h_ps, "")
        if target_ps and h_ps == target_ps:
            h["scope"] = 0
        elif target_client and h_client and _clients_match(h_client, target_client):
            h["scope"] = 1
        else:
            h["scope"] = 2
    history_solutions.sort(key=lambda h: h["scope"])
    history_solutions = history_solutions[:12]

    # Pobierz również powiązane dokumenty/schematy PDF z tabeli solution_documents
    schema_pdf_references = []
    extracted_sheet_numbers = set()
    extracted_history_symbols = set()

    if history_solutions:
        sol_ids = [h["record_id"] for h in history_solutions]
        s_placeholders = ",".join("?" for _ in sol_ids)
        cur.execute(f"""
            SELECT sd.id, sd.solution_id, sd.filename, sd.filesize, s.tytul, r.element
            FROM solution_documents sd
            JOIN solutions s ON sd.solution_id = s.id
            JOIN records r ON s.record_id = r.id
            WHERE r.id IN ({s_placeholders}) ORDER BY sd.id;
        """, sol_ids)
        for r in cur.fetchall():
            doc = dict(r)
            fn = doc.get("filename") or ""
            # Wykryj powiązany numer arkusza z nazwy pliku (np. "EoE arkusz 25 z 54...")
            m_sheet = re.search(r"(?:arkusz|ark|sheet|strona)\s*([0-9]+)", fn, re.IGNORECASE)
            if m_sheet:
                sh_num = m_sheet.group(1)
                doc["sheet_number"] = sh_num
                extracted_sheet_numbers.add(sh_num)
                # Odszukaj powiązanie w głównym schemacie Zuken danej serii
                cur.execute("""
                    SELECT sh.page_number, sch.id as schematic_id, sch.filename
                    FROM zuken_pdf_sheets sh
                    JOIN zuken_pdf_schematics sch ON sh.schematic_id = sch.id
                    WHERE sh.sheet_number = ?
                    ORDER BY sch.is_active DESC
                    LIMIT 1;
                """, (sh_num,))
                m_row = cur.fetchone()
                if m_row:
                    doc["master_schematic_id"] = m_row["schematic_id"]
                    doc["master_page_number"] = m_row["page_number"]
                    doc["master_filename"] = m_row["filename"]
            schema_pdf_references.append(doc)

        # Wyciągnij aparaty i symbole z potwierdzonych rozwiązań naprawczych
        for h in history_solutions:
            txt = f"{h.get('tytul', '')} {h.get('opis', '')}"
            found_syms = re.findall(r"\b(?:[XFKM]-?[0-9]{1,4}[A-Z]?|X[0-9]{2,4}|FH[0-9]+|RT[0-9]+|[=+\-][A-Z0-9_\+\-]+)\b", txt.upper())
            for s in found_syms:
                clean_s = s.lstrip("-+=:")
                if len(clean_s) >= 2:
                    # Ochrona przed pomyłkami w historycznych wpisach (np. X258 wpisany przy interkomie)
                    if is_intercom_query and clean_s in ["X258", "X244"]:
                        continue
                    if is_carnation_query and clean_s in ["X45", "X49", "X260", "A101"]:
                        continue
                    if is_radio_query and clean_s in ["X258", "X244", "X45", "X49", "X260", "A101"]:
                        continue
                    extracted_history_symbols.add(clean_s)

    expanded_queries = set()
    for tok in tokens:
        if len(tok) >= 3:
            expanded_queries.add(tok)
        for k, syns in SIGNAL_SYNONYMS.items():
            if k in tok or tok in k:
                for syn in syns:
                    expanded_queries.add(syn)

    # Priorytetyzacja zapytań o połączenia wiązki:
    # Wyodrębnienie fraz złożonych (np. '12V SOCKET 3', 'MARKER LIGHT') i kategoryzacja tokenów
    compound_phrases, specific_tokens, generic_tokens, has_specific = extract_query_phrases_and_tokens(search_text, expanded_queries)

    # 1. Dokładne frazy z wariantu, złożone (np. MARKER LIGHT, 12V SOCKET 3) oraz aparaty z historii i zapytania
    primary_queries = []
    for vp in variant_phrases:
        if vp not in primary_queries:
            primary_queries.append(vp)
    for vs in variant_symbols:
        clean_vs = vs.lstrip("-+=:")
        if clean_vs not in primary_queries:
            primary_queries.append(clean_vs)
    for cp in compound_phrases:
        if cp not in primary_queries:
            primary_queries.append(cp)
    for hs in extracted_history_symbols:
        if hs not in primary_queries:
            primary_queries.append(hs)
    for tok in tokens:
        if re.match(r"^[XFKM]-?[0-9]+", tok) or tok in ["X245", "X246", "X248"]:
            if tok not in primary_queries:
                primary_queries.append(tok)

    # 2. Specyficzne sygnały (dłuższe frazy i nazwy funkcji)
    secondary_queries = [q for q in expanded_queries if q not in primary_queries and len(q) >= 4]
    general_queries = [q for q in expanded_queries if q not in primary_queries and q not in secondary_queries]

    ordered_queries = primary_queries + secondary_queries + general_queries

    # Szukamy połączeń w wybranych projektach
    proj_ids = [p["id"] for p in candidate_projects] if candidate_projects else []
    proj_placeholders = ",".join("?" for _ in proj_ids) if proj_ids else "0"

    matched_connections = []
    seen_conn_keys = set()

    for q in ordered_queries[:16]:
        query_pattern = f"%{q}%"
        sql = f"""
            SELECT c.*, p.project_name, p.revision_name, p.revision_date
            FROM zuken_connections c
            JOIN zuken_projects p ON c.project_id = p.id
            WHERE c.project_id IN ({proj_placeholders})
              AND (c.signal LIKE ? OR c.signal_name LIKE ? OR c.from_device LIKE ? OR c.to_device LIKE ? OR c.cable_name LIKE ?)
            ORDER BY c.project_id, c.id
            LIMIT 40;
        """
        params = proj_ids + [query_pattern, query_pattern, query_pattern, query_pattern, query_pattern]
        cur.execute(sql, params)
        for row in cur.fetchall():
            r_dict = dict(row)
            key = (r_dict["signal"], r_dict["from_device"], r_dict["from_pin"], r_dict["to_device"], r_dict["to_pin"])
            if key not in seen_conn_keys:
                seen_conn_keys.add(key)
                matched_connections.append(r_dict)

    # Posortuj połączenia tak, aby obwody powiązane z kluczowymi aparatami, historią i frazami były na samej górze
    def _conn_priority(c):
        score = 0
        txt = f"{c.get('from_device', '')} {c.get('to_device', '')} {c.get('signal', '')} {c.get('signal_name', '')}".upper()
        for vp in variant_phrases:
            if vp.upper() in txt:
                score += 80
        for vs in variant_symbols:
            clean_vs = vs.lstrip("-+=:")
            if clean_vs.upper() in txt:
                score += 60
        for cp in compound_phrases:
            if cp.upper() in txt:
                score += 50
        for pq in primary_queries:
            if pq.upper() in txt:
                score += 15
        for sq in secondary_queries:
            if sq.upper() in txt:
                score += 2
        return score

    matched_connections.sort(key=lambda c: -_conn_priority(c))

    # Wyciągnij aparaty i sygnały z czołowych zidentyfikowanych obwodów do wyszukiwania w PDF
    candidate_circuit_devices = set()
    candidate_circuit_signals = set()
    for c in matched_connections[:15]:
        if c.get("from_device"):
            candidate_circuit_devices.add(c["from_device"])
        if c.get("to_device"):
            candidate_circuit_devices.add(c["to_device"])
        if c.get("signal"):
            candidate_circuit_signals.add(c["signal"])

    # ═══════════════════════════════════════════════════════════════
    # ANALIZA RÓŻNIC REWIZJI (REVISION DIFF)
    # ═══════════════════════════════════════════════════════════════
    revision_notes = []
    # Rewizja = odrębny project_name (pliki Connection/BOM tej samej rewizji tworzą osobne wiersze)
    distinct_revs = {}
    for p in candidate_projects:
        key = p.get("project_name") or p.get("filename") or p.get("id")
        cur_rev = distinct_revs.get(key)
        if cur_rev is None or (p.get("revision_date") or "") < (cur_rev.get("revision_date") or ""):
            distinct_revs[key] = p
    rev_projects = list(distinct_revs.values())
    if len(rev_projects) > 1:
        # Sprawdzamy czy są różne rewizje (np. 2025 vs 2026 poprawka drzwi)
        p_base = min(rev_projects, key=lambda x: x.get("revision_date") or "")
        p_new = max(rev_projects, key=lambda x: x.get("revision_date") or "")
        
        # Jeśli usterka dotyczy drzwi lub styków
        if any(k in search_text.upper() for k in ["DRZWI", "DOOR", "DPR", "DPL", "PRZESUW", "KRAŃCÓW", "KRANCOW"]):
            revision_notes.append({
                "type": "warning",
                "title": zsmsg("revWarnTitle", lang),
                "text": zsmsg("revWarnText", lang, p=p_new["project_name"], r=p_new["revision_name"])
            })
        else:
            revision_notes.append({
                "type": "info",
                "title": zsmsg("revInfoTitle", lang),
                "text": zsmsg("revInfoText", lang, b=p_base["revision_name"], n=p_new["revision_name"])
            })

    # ═══════════════════════════════════════════════════════════════
    # WYSZUKIWANIE W ARKUSZACH SCHEMATU PDF
    # ═══════════════════════════════════════════════════════════════
    all_circuit_devices = set(candidate_circuit_devices)
    all_circuit_devices.update(variant_symbols)
    all_extra_tokens = set(expanded_queries).union(variant_symbols).union(variant_phrases)

    # Kluczowe symbole priorytetowe z wariantu i zapytania
    primary_key_symbols = set(variant_symbols)
    for tok in tokens:
        if re.match(r"^[XFKM]-?[0-9]+", tok):
            primary_key_symbols.add(tok)

    pdf_sheet_matches = find_pdf_sheets_for_query(
        search_text,
        ps_code=ps_code,
        extra_tokens=all_extra_tokens,
        explicit_sheet_numbers=list(extracted_sheet_numbers) if extracted_sheet_numbers else None,
        circuit_devices=list(all_circuit_devices),
        circuit_signals=list(candidate_circuit_signals),
        primary_symbols=list(primary_key_symbols),
        category=typ,
        lang=lang
    )

    # ═══════════════════════════════════════════════════════════════
    # PRZYGOTOWANIE PUNTÓW KONTROLNYCH (TEST POINTS & CIRCUITS)
    # ═══════════════════════════════════════════════════════════════
    circuits_grouped = {}
    test_points = []
    involved_devices = set()

    for c in matched_connections[:25]:
        sig = c["signal"] or zsmsg("sigUnnamed", lang)
        if sig not in circuits_grouped:
            circuits_grouped[sig] = []

        from_desc = explain_device_code(c["from_device"], glossary_map, lang=lang)
        to_desc = explain_device_code(c["to_device"], glossary_map, lang=lang)

        # Znajdź arkusze w aktywnym schemacie PDF powiązane z tym połączeniem
        link_sheets = []
        item_tokens = []
        for dev_val in [c["from_device"], c["to_device"]]:
            if dev_val:
                item_tokens.append(dev_val)
                clean_d = re.sub(r"^[=+\-:]+", "", dev_val)
                if clean_d:
                    item_tokens.append(clean_d)
                m_dev = re.search(r"(-[A-Za-z0-9_]+)", dev_val)
                if m_dev:
                    item_tokens.append(m_dev.group(1))
                    item_tokens.append(m_dev.group(1).lstrip("-"))
        if sig and sig != zsmsg("sigUnnamed", lang):
            item_tokens.append(sig)
        if c.get("wire_number"):
            item_tokens.append(c["wire_number"])

        if item_tokens:
            tokens_p = ",".join("?" for _ in item_tokens)
            cur.execute(f"""
                SELECT page_number, sheet_number, sheet_title, schematic_id FROM (
                    SELECT DISTINCT sh.page_number, sh.sheet_number, sh.sheet_title, sch.id as schematic_id
                    FROM zuken_pdf_symbols sym
                    JOIN zuken_pdf_sheets sh ON sym.sheet_id = sh.id
                    JOIN zuken_pdf_schematics sch ON sym.schematic_id = sch.id
                    WHERE sch.is_active = 1
                      AND (sym.symbol_clean IN ({tokens_p}) OR sym.symbol_name IN ({tokens_p}))
                ) t
                ORDER BY (
                    CASE 
                        WHEN sheet_title LIKE '%OUTLET%' OR sheet_title LIKE '%SOCKET%' THEN 0
                        WHEN sheet_title LIKE '%DOOR%' THEN 0
                        WHEN sheet_title LIKE '%BLUES%' THEN 0
                        WHEN sheet_title LIKE '%HVAC%' THEN 0
                        WHEN sheet_title LIKE '%MARKER%' THEN 0
                        ELSE 1
                    END
                ), page_number ASC, schematic_id ASC
                LIMIT 4;
            """, item_tokens + item_tokens)
            for r in cur.fetchall():
                link_sheets.append({
                    "page": r[0],
                    "sheet": r[1],
                    "title": r[2],
                    "schematic_id": r[3],
                    "url": f"/api/zuken/pdf/view/{r[3]}#page={r[0]}"
                })

        circuits_grouped[sig].append({
            "from": c["from_device"],
            "from_pin": c["from_pin"],
            "from_desc": from_desc,
            "to": c["to_device"],
            "to_pin": c["to_pin"],
            "to_desc": to_desc,
            "wire_color": c["wire_color"],
            "wire_type": c["wire_type"],
            "cross_section": c["cross_section"],
            "wire_number": c["wire_number"],
            "signal_name": c.get("signal_name", ""),
            "length": c.get("length", ""),
            "length_formatted": format_wire_length(c.get("length", ""), lang=lang),
            "project_rev": c["revision_name"],
            "sheets": link_sheets
        })

        if c["from_device"]:
            involved_devices.add((c["from_device"], from_desc))
        if c["to_device"]:
            involved_devices.add((c["to_device"], to_desc))

    # Wygenerowanie listy urządzeń i ich objaśnień
    device_glossary_list = [
        {"code": dev, "description": desc}
        for dev, desc in sorted(involved_devices) if desc and desc != dev
    ]

    conn.close()

    # ═══════════════════════════════════════════════════════════════
    # DEDYKOWANE KOMPONENTY Z BOM (ZŁĄCZA, BEZPIECZNIKI, OPRAWKI)
    # ═══════════════════════════════════════════════════════════════
    bom_dev_codes = set()
    for c in matched_connections:
        if c.get("from_device"):
            bom_dev_codes.add(c["from_device"])
        if c.get("to_device"):
            bom_dev_codes.add(c["to_device"])
    for tok in tokens:
        if len(tok) >= 2:
            bom_dev_codes.add(tok)
    for hs in extracted_history_symbols:
        bom_dev_codes.add(hs)
    for vs in variant_symbols:
        clean_vs = vs.lstrip("-+=:")
        if clean_vs:
            bom_dev_codes.add(clean_vs)

    bom_components = find_bom_components_for_devices(list(bom_dev_codes), ps_code=ps_code, lang=lang)

    # Informacje logiczne ze sterownika projektu (Carnation/Acetech/... — jeśli dostępne)
    controller_logic = get_controller_diagnostic_info(
        ps_code=ps_code, query_text=" ".join(circuit_sig_names) or search_text, lang=lang)

    # Reworki projektu: ostrzeżenie, gdy zapytanie/obwód dotyczy złącza
    # objętego reworkiem (pinout na produkcji może odbiegać od schematu).
    rework_map = get_rework_map(ps_code) if ps_code else {}
    hit_reworks = []
    if rework_map:
        for c in matched_connections:
            for dev in (c.get("from_device"), c.get("to_device")):
                key = (clean_device_code(dev or "") or "").upper()
                for rw in rework_map.get(key, []):
                    if rw not in hit_reworks:
                        hit_reworks.append(rw)
        for tok in tokens:
            base_tok = tok.split(":")[0]
            key = (clean_device_code(base_tok) or base_tok).upper()
            for rw in rework_map.get(key, []):
                if rw not in hit_reworks:
                    hit_reworks.append(rw)

    # Podsumowanie i wygenerowanie zaleceń krok po kroku
    recommendations = []
    for rw in hit_reworks[:3]:
        recommendations.append(zsmsg("reworkHit", lang,
                                     n=rw.get("connector") or "",
                                     v=rw.get("title") or ""))
    if controller_logic and controller_logic.get("diagnostic_summary"):
        recommendations.append(zsmsg("controllerRec", lang,
                                     n=controller_logic.get("controller", ""),
                                     v=controller_logic["diagnostic_summary"]))

    if focused_solution:
        recommendations.append(zsmsg("recFocusVariant", lang, n=focused_solution.get("numer", ""), t=focused_solution.get("tytul", "")))
    elif current_record_solutions:
        top_sol = current_record_solutions[0]
        sol_hint = f" ({top_sol.get('tytul')})" if top_sol.get("tytul") else ""
        recommendations.append(zsmsg("recVariants", lang, n=len(current_record_solutions), h=sol_hint))
    elif history_solutions:
        top_sol = history_solutions[0]
        sol_hint = f" ({top_sol.get('tytul')})" if top_sol.get("tytul") else ""
        recommendations.append(zsmsg("recHistory", lang, n=len(history_solutions), h=sol_hint))

    if circuits_grouped:
        recommendations.append(zsmsg("recCheckPower", lang))
        recommendations.append(zsmsg("recCheckContinuity", lang))
        recommendations.append(zsmsg("recCheckPlugs", lang))
        if bom_components:
            recommendations.append(zsmsg("recBom", lang, n=len(bom_components)))
        if pdf_sheet_matches:
            recommendations.append(zsmsg("recPdfQ", lang, n=len(pdf_sheet_matches)))
    elif pdf_sheet_matches:
        recommendations.append(zsmsg("recPdfDev", lang, n=len(pdf_sheet_matches)))
    else:
        recommendations.append(zsmsg("recNoMatch", lang))

    return {
        "status": "success",
        "search_query": search_text,
        "matched_projects": candidate_projects,
        "circuits": circuits_grouped,
        "total_circuits": len(circuits_grouped),
        "bom_components": bom_components,
        "total_bom_components": len(bom_components),
        "pdf_sheet_matches": pdf_sheet_matches,
        "device_glossary": device_glossary_list[:15],
        "history_solutions": history_solutions,
        "history_context": {"ps": target_ps, "client": target_client or ""},
        "current_solutions": current_record_solutions,
        "focused_solution": focused_solution,
        "schema_pdf_references": schema_pdf_references,
        "revision_notes": revision_notes,
        "controller_logic": controller_logic,
        "reworks": hit_reworks,
        "recommendations": recommendations
    }


# ═══════════════════════════════════════════════════════════════════
# ZESTAWIENIA ZUKEN E3: SPIS ZŁĄCZY Z PINOUTEM, BEZPIECZNIKI, PRZEKAŹNIKI (PS)
# ═══════════════════════════════════════════════════════════════════

def _natural_sort_key(s):
    """Klucz sortowania naturalnego (np. 'F9' < 'F11', '2' < '10')."""
    p = str(s or "").strip().lower()
    return tuple((0, int(t)) if t.isdigit() else (1, t)
                 for t in re.split(r"(\d+)", p) if t)


def get_available_ps_projects(lang="pl"):
    """
    Zwraca listę projektów PS wykrytych w katalogu Baza wiedzy oraz w bazie danych SQLite.
    Dla każdego projektu zwraca status dostępnych plików (BOM, Connection, PDF, E3S)
    oraz liczbę wygenerowanych złączy, bezpieczników i przekaźników.
    """
    init_zuken_tables()
    conn = get_db()
    cur = conn.cursor()

    # 1. Projekty z tabeli zuken_ps_summaries
    cur.execute("""
        SELECT ps_code, project_name, client, connectors_count, fuses_count, relays_count, generated_at, source_files
        FROM zuken_ps_summaries ORDER BY id;
    """)
    summaries_map = {r["ps_code"]: dict(r) for r in cur.fetchall()}

    # 2. Projekty z tabeli zuken_projects
    cur.execute("""
        SELECT DISTINCT ps_codes, project_name, client
        FROM zuken_projects
        WHERE ps_codes IS NOT NULL AND ps_codes != '' ORDER BY 1, 2, 3;
    """)
    db_projects = {}
    for r in cur.fetchall():
        for ps in r["ps_codes"].split(","):
            ps_clean = ps.strip().upper()
            if ps_clean and ps_clean not in db_projects:
                db_projects[ps_clean] = {
                    "project_name": r["project_name"],
                    "client": r["client"]
                }

    # 3. Projekty wykryte w strukturze podfolderów Baza wiedzy
    kb_projects = {}
    if os.path.exists(BAZA_WIEDZY_DIR):
        for entry in os.listdir(BAZA_WIEDZY_DIR):
            folder_path = os.path.join(BAZA_WIEDZY_DIR, entry)
            if os.path.isdir(folder_path) and entry.lower() not in ("zdjecia_komponentow", KB_COMPONENTS_DIR.lower()):
                m_ps = re.search(r"PS\d{4,}", entry, re.I)
                ps_code = (m_ps.group(0) if m_ps else entry).upper()
                try:
                    files = [os.path.basename(p) for p, _, _ in _kb_iter_files(folder_path)]
                except Exception:
                    files = []
                has_bom = any("bom" in f.lower() and f.lower().endswith(".xlsx") for f in files)
                has_conn = any(_kb_classify_file(f) == "conn" for f in files)
                has_pdf = any(f.lower().endswith(".pdf") for f in files)
                has_e3s = any(f.lower().endswith(".e3s") for f in files)

                kb_projects[ps_code] = {
                    "folder_name": entry,
                    "folder_path": folder_path,
                    "has_bom": has_bom,
                    "has_conn": has_conn,
                    "has_pdf": has_pdf,
                    "has_e3s": has_e3s,
                    "files_count": len(files)
                }

    all_ps_codes = sorted(set(list(db_projects.keys()) + list(kb_projects.keys()) + list(summaries_map.keys())))
    if not all_ps_codes and os.path.exists(os.path.join(BAZA_WIEDZY_DIR, "PS011871")):
        all_ps_codes = ["PS011871"]

    result = []
    for ps in all_ps_codes:
        kb_info = kb_projects.get(ps, {
            "folder_name": ps,
            "folder_path": os.path.join(BAZA_WIEDZY_DIR, ps),
            "has_bom": False,
            "has_conn": False,
            "has_pdf": False,
            "has_e3s": False,
            "files_count": 0
        })
        db_info = db_projects.get(ps, {})
        summ_info = summaries_map.get(ps, {})

        result.append({
            "ps_code": ps,
            "project_name": summ_info.get("project_name") or db_info.get("project_name") or zsmsg("projectN", lang, v=ps),
            "client": summ_info.get("client") or db_info.get("client") or ("EOE Ambulance" if "EOE" in ps or ps == "PS011871" else zsmsg("specialClient", lang)),
            "folder_name": kb_info["folder_name"],
            "exists_in_kb": os.path.exists(kb_info["folder_path"]),
            "has_bom": kb_info["has_bom"],
            "has_connection": kb_info["has_conn"],
            "has_pdf": kb_info["has_pdf"],
            "has_e3s": kb_info["has_e3s"],
            "files_count": kb_info["files_count"],
            "has_summaries": bool(summ_info.get("generated_at")),
            "connectors_count": summ_info.get("connectors_count", 0),
            "fuses_count": summ_info.get("fuses_count", 0),
            "relays_count": summ_info.get("relays_count", 0),
            "generated_at": summ_info.get("generated_at", "")
        })

    conn.close()
    return result


def _populate_ps_box_fuses(cur, ps_code):
    """Pozycje bezpieczników w skrzynkach niewidoczne w raporcie połączeń
    (np. box COMMS FUSE — raport agreguje je do splice'ów -SP). Wykrywane
    geometrycznie na stronach aktywnego schematu; nazwa skrzynki z
    dominującej rodziny sygnałów wyjść (COMMS IGN vs COMMS PERM)."""
    # schematy PS faktycznie zawierajace symbole -F (nie polegamy na
    # is_active — u Walii aktywna jest datasheet wtyczki, nie plansza)
    _bschems = cur.execute("""
        SELECT s.id, s.filepath, s.file_mtime FROM zuken_pdf_schematics s
        WHERE COALESCE(s.doc_kind,'schematic')='schematic' AND s.ps_code=?
          AND (SELECT COUNT(*) FROM zuken_pdf_symbols y
               WHERE y.schematic_id=s.id
                 AND y.symbol_name GLOB '-F[0-9]*') >= 10
        ORDER BY s.is_active DESC, s.id DESC""", (ps_code,)).fetchall()
    if not _bschems:
        return
    # sygnał na urządzeniu wyjściowym (z raportów tego PS; klucz = sufiks
    # kodu, bo etykiety na schemacie są gołe: -X206 -> 'X206')
    _sig_of = {}
    for fd, td, sn, s in cur.execute("""
        SELECT c.from_device, c.to_device, c.signal_name, c.signal
        FROM zuken_connections c JOIN zuken_projects p
          ON c.project_id = p.id
        WHERE p.ps_codes = ? ORDER BY c.id""", (ps_code,)):
        for dv in (fd, td):
            if dv:
                dk = dv.rsplit('-', 1)[-1].rstrip("'\"")
                if dk not in _sig_of:
                    _sig_of[dk] = sn or s or ""
    boxes_all = []
    for _bschem in _bschems:
        _bpath = resolve_kb_filepath(_bschem["filepath"], heal_db=True)
        if not _bpath or not os.path.exists(_bpath):
            continue
        _bpg = [r[0] for r in cur.execute("""
            SELECT page_number FROM zuken_pdf_sheets
            WHERE schematic_id = ? AND raw_text LIKE '%A%' ORDER BY id""",
            (_bschem["id"],)).fetchall()]
        for pg in _bpg:
            for bx in _pdf_fuse_boxes(_bschem["id"], _bpath, pg,
                                      _bschem["file_mtime"]):
                bx['schem_id'] = _bschem["id"]
                boxes_all.append(bx)

    def _out_sig(dev):
        return _sig_of.get((dev or '').lstrip('-').rstrip("'\""), '')

    # nazwa boxa z opisu wydrukowanego przy złączach wyjść na schemacie
    # ('COMMS IGN' / 'COMMS PERM FEED'), fallback: sygnał z raportu;
    # tej samej nazwie dokładamy licznik żeby nie skleić dwóch skrzynek
    name_cnt = {}
    for bx in boxes_all:
        words = [w.upper() for c in bx['cells']
                 for w in (c.get('out_desc') or '').split()]
        if not words:
            sigs = [_out_sig(c['out_dev']) for c in bx['cells']]
            words = [w.upper() for s in sigs for w in (s or '').split()]
        words = [w for w in words if w not in ('FEED', 'GN', 'GND')]
        common = [w for w in dict.fromkeys(words) if words.count(w) >= 2]
        nm = ' '.join(common[:2]) or 'BOX'
        name_cnt[nm] = name_cnt.get(nm, 0) + 1
        bx['name'] = nm + (' p{}'.format(bx['page']) if nm == 'BOX' else
                           ('-{}'.format(name_cnt[nm])
                            if name_cnt[nm] > 1 else ''))
        for c in bx['cells']:
            c['out_signal'] = _out_sig(c['out_dev'])
    cur.execute("DELETE FROM zuken_ps_box_fuses WHERE ps_code = ?;",
                (ps_code,))
    seen_keys = set()
    for bx in boxes_all:
        seen_cells = set()
        for i, c in enumerate(bx['cells'], 1):
            # litera+cyfra z końców gniazda ('A1'); duplikat/brak → indeks
            if not c['cell'] or c['cell'] in seen_cells:
                c['cell'] = str(i)
            seen_cells.add(c['cell'])
            # ten sam box na kilku dokumentach PS → jeden wiersz
            dk = (bx['name'], c['cell'], c['rating'], c['out_dev'])
            if dk in seen_keys:
                continue
            seen_keys.add(dk)
            cur.execute("""
                INSERT INTO zuken_ps_box_fuses
                (ps_code, box_name, cell, rating, out_dev,
                 out_signal, feed_label, page_number, pos_x,
                 pos_y, confidence)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (ps_code, bx['name'], c['cell'], c['rating'],
                 c['out_dev'], c.get('out_signal', ''),
                 c['feed_label'], bx['page'], c['x'], c['y'],
                 'high' if c['out_dev'] else 'low'))


def _socket_relay_pinmap(cur, schem_row, sock_dev, k_clean, conts,
                         sock_art=""):
    """Mapowanie pinów gniazda przekaźnika (N_2 w raporcie) na styki
    przekaźnika (30/85/86/87/87a). Raport nie zna przypisania — numery
    styków są wydrukowane na schemacie przy pinach gniazda, a etykiety
    przewodów stoją w ich kolumnach. Zwraca {pin: relay_pin}.

    Strony-kandydaci: arkusz, gdzie gniazdo i symbol -K występują razem,
    a gdy gniazdo jest na innym arkuszu niż przekaźnik (K3/X319) — sam
    arkusz symbolu -K (etykiety styków stoją przy jego obrysie, przewody
    gniazda prowadzą do niego przez sieć)."""
    if not (schem_row and conts):
        return {}
    schem_path = resolve_kb_filepath(schem_row["filepath"], heal_db=True)
    if not schem_path or not os.path.exists(schem_path):
        return {}
    schem_id, schem_mtime = schem_row["id"], schem_row["file_mtime"]
    sock_clean = clean_device_code(sock_dev) or sock_dev
    pin_tok = re.compile(r"^(30|85|86|87|87a|87b)$", re.IGNORECASE)
    sock_pages = {r[0] for r in cur.execute(
        "SELECT page_number FROM zuken_pdf_symbols WHERE schematic_id = ?"
        " AND symbol_clean = ?;", (schem_id, sock_clean)).fetchall()}
    k_pages = {r[0] for r in cur.execute(
        "SELECT page_number FROM zuken_pdf_symbols WHERE schematic_id = ?"
        " AND symbol_clean GLOB 'K[0-9]*';", (schem_id,)).fetchall()}
    pages = sorted(sock_pages & k_pages)
    if k_clean:
        pages += [r[0] for r in cur.execute(
            "SELECT page_number FROM zuken_pdf_symbols"
            " WHERE schematic_id = ? AND symbol_clean = ?;",
            (schem_id, k_clean)).fetchall() if r[0] not in pages]
    # sygnały przewodów na pinach gniazda z raportu — rekord styku
    # przechowuje je w 'signal', ale część gniazd ma je puste
    pin_sigs = {}
    for _r in cur.execute("""
            SELECT from_device, from_pin, to_device, to_pin, signal,
                   signal_name, wire_number
            FROM zuken_connections
            WHERE from_device = ? OR to_device = ? ORDER BY id;
            """, (sock_dev, sock_dev)).fetchall():
        if _r["from_device"] == sock_dev:
            _p = _r["from_pin"]
        else:
            _p = _r["to_pin"]
        if _p:
            pin_sigs.setdefault(_p, set()).update(
                s for s in (_r["signal"], _r["wire_number"]) if s)
    out = {}
    for pg in pages:
        if pg not in k_pages:
            continue
        toks = _pdf_page_text_positions(schem_id, schem_path, pg,
                                        schem_mtime)
        if not toks:
            continue
        rpins = [(x, y, t) for x, y, t in toks if pin_tok.fullmatch(t)]
        if len(rpins) < 3:
            continue
        # skupisko etykiet styków przy gnieździe (nie cyfry z innych plansz)
        cx = sum(p[0] for p in rpins) / len(rpins)
        cy = sum(p[1] for p in rpins) / len(rpins)
        rpins = [p for p in rpins
                 if abs(p[0] - cx) <= 90 and abs(p[1] - cy) <= 90]
        if len(rpins) < 3:
            continue
        tok_by_txt = {}
        for x, y, t in toks:
            tok_by_txt.setdefault(t, []).append((x, y))
        for c in conts:
            pin = str(c.get("pin") or "")
            sigs = set(pin_sigs.get(pin) or ())
            s0 = (c.get("signal") or c.get("wire_number") or "").strip()
            if s0:
                sigs.add(s0)
            if pin in out or not sigs:
                continue
            best = None
            for sig in sigs:
                for wx, wy in tok_by_txt.get(sig, ()):
                    for px, py, pt in rpins:
                        # odległość 2D — etykieta przewodu leży wzdłuż
                        # przewodu; samo dx myli pionowe pary styków
                        # (85/86, 87/87a) stojące w jednej kolumnie
                        d = (wx - px) ** 2 + (wy - py) ** 2
                        if d <= 90 * 90 and (best is None or d < best[0]):
                            best = (d, pt.upper())
            if best:
                out[pin] = best[1]
        if out:
            break
    # domknięcie: przewody bez etykiety na stronie dostają wolne styki —
    # 'AUX/Supply/IGN' to strona cewki 86, 'GND/999' to wspólny 30
    if out:
        free = {p.upper() for _x, _y, p in rpins} - set(out.values())
        for c in conts:
            pin = str(c.get("pin") or "")
            if pin in out or not free:
                continue
            sig = ((c.get("signal_name") or "") + " "
                   + (c.get("signal") or "")).lower()
            want = None
            if re.search(r"gnd|999|masa", sig):
                want = "30" if "30" in free else (
                    "85" if "85" in free else None)
            elif re.search(r"supply|aux|ign|feed|perm", sig):
                want = "86" if "86" in free else (
                    "87" if "87" in free else None)
            if want:
                out[pin] = want
                free.discard(want)
    # mapa komorek gniazda z bazy pinoutów (zuken_conn_pinouts,
    # pins_map {"relay": {pin: styk}}) — weryfikowana ze schematu,
    # nadpisuje geometrię tam, gdzie etykiet nie da się odczytać
    # (87a drukowane graficznie) lub są mylone
    if sock_art:
        try:
            _pr = cur.execute(
                "SELECT pins_map FROM zuken_conn_pinouts"
                " WHERE article = ?;", (sock_art,)).fetchone()
            _pm = json.loads(_pr["pins_map"]) if _pr else None
            _rel = (_pm.get("relay") or {}) if isinstance(_pm, dict) else {}
            _cpins = {str(c.get("pin") or "") for c in conts}
            for _p, _rp in _rel.items():
                if str(_p) in _cpins:
                    out[str(_p)] = str(_rp).upper()
        except Exception:
            pass
    return out


def generate_ps_technical_summaries(ps_code, lang="pl"):
    """
    Ekstrahuje i generuje do bazy SQLite zestawienia dla wybranego projektu PS:
    1. Złącza z kompletnym pinoutem (Device, kody artykułów BOM, piny, sygnały, przewody, cele)
    2. Bezpieczniki (kod aparatu, wartość A, typ, oprawka, chronione obwody)
    3. Przekaźniki (kod aparatu, funkcja, typ, oprawka, rozpiska styków)
    """
    if not ps_code:
        return {"status": "error", "message": zsmsg("psMissing", lang),
                "message_key": "psMissing", "message_params": {}}

    ps_code = str(ps_code).strip().upper()
    init_zuken_tables()

    # Sprawdź czy pliki dla tego PS są w katalogu Baza wiedzy i zaimportuj jeśli potrzeba
    # (rekurencyjnie — pliki mogą leżeć w podfolderach-kategoriach dokumentów)
    kb_ps_dir = _kb_dir_for_ps(ps_code)
    if os.path.exists(kb_ps_dir):
        try:
            for full_path, rel, category in _kb_iter_files(kb_ps_dir):
                _kb_manifest_mark(ps_code, rel, full_path, _kb_process_file(full_path, rel, ps_code, category, lang))
        except Exception as ex:
            print(f"[ZUKEN IMPORT WARNING] Błąd skanowania katalogu {kb_ps_dir}: {ex}")

    conn = get_db()
    cur = conn.cursor()

    # Projekty powiązane z tym PS (manifest folderu KB ma pierwszeństwo;
    # bez fallbacku do wszystkich projektów — powtarzalne numery złączy
    # sklejały wiązki różnych klientów w jedno zestawienie)
    projects = _ps_project_rows(cur, ps_code)

    conn_proj_ids = [p["id"] for p in projects if "bom" not in p["filename"].lower()]
    bom_proj_ids = [p["id"] for p in projects if "bom" in p["filename"].lower()]

    if not conn_proj_ids and not bom_proj_ids:
        conn.close()
        return {"status": "error", "message": f"Brak zaimportowanych projektów Zuken dla {ps_code}.",
                "message_key": "noZukenProjects", "message_params": {"ps": ps_code}}

    # Wykryj format każdego projektu połączeń:
    # - format "CON" (*_CON.xlsx): kolumna wire_number wypełniona, signal = nazwa sygnału
    # - format "Connection" (Connection_*.xlsx): wire_number zawsze pusty, signal = numer przewodu
    con_format_ids = set()
    if conn_proj_ids:
        ph_fmt = ",".join("?" for _ in conn_proj_ids)
        cur.execute(f"""
            SELECT project_id FROM zuken_connections
            WHERE project_id IN ({ph_fmt}) AND wire_number IS NOT NULL AND wire_number != ''
            GROUP BY project_id;
        """, conn_proj_ids)
        con_format_ids = {r[0] for r in cur.fetchall()}

    def _norm_sig_wire(row):
        """Normalizuje parę (numer_przewodu, nazwa_sygnału) wg formatu projektu źródłowego."""
        sig = (row["signal"] or "").strip()
        wn = (row["wire_number"] or "").strip()
        if row["project_id"] in con_format_ids:
            return wn, sig
        return (wn or sig), (sig if wn else "")

    glossary = get_glossary_dict()

    # Usuń stare wpisy zestawień dla tego PS
    cur.execute("DELETE FROM zuken_ps_connectors WHERE ps_code = ?;", (ps_code,))
    cur.execute("DELETE FROM zuken_ps_fuses WHERE ps_code = ?;", (ps_code,))
    cur.execute("DELETE FROM zuken_ps_relays WHERE ps_code = ?;", (ps_code,))

    # ═══════════════════════════════════════════════════════════════
    # 1. GENEROWANIE SPISU ZŁĄCZY Z PINOUTEM
    # ═══════════════════════════════════════════════════════════════
    connectors_map = {}

    if conn_proj_ids:
        ph_conn = ",".join("?" for _ in conn_proj_ids)
        cur.execute(f"""
            SELECT project_id, signal, signal_name, from_device, from_component, from_pin,
                   to_device, to_component, to_pin,
                   wire_number, wire_type, wire_color, cross_section, cable_name, length
            FROM zuken_connections
            WHERE project_id IN ({ph_conn})
            ORDER BY id;
        """, conn_proj_ids)
        conn_rows = cur.fetchall()

        for r in conn_rows:
            f_dev = (r["from_device"] or "").strip()
            t_dev = (r["to_device"] or "").strip()
            f_pin = (r["from_pin"] or "").strip()
            t_pin = (r["to_pin"] or "").strip()
            w_num, sig = _norm_sig_wire(r)
            w_col = (r["wire_color"] or "").strip()
            w_cs = (r["cross_section"] or "").strip()
            w_type = (r["wire_type"] or "").strip()
            w_len = (r["length"] or "").strip()
            w_cab = (r["cable_name"] or "").strip()
            if not (w_num or sig or w_col or w_cs or w_type or w_len or w_cab):
                # "Ślepy" zapis bez żadnych danych przewodu — artefakt schematu
                continue

            for dev, pin, target_dev, target_pin in [
                (f_dev, f_pin, t_dev, t_pin),
                (t_dev, t_pin, f_dev, f_pin)
            ]:
                if not dev or not pin:
                    continue
                # Filtrujemy tylko rzeczywiste złącza (-X)
                dev_up = dev.upper()
                is_conn = ("-X" in dev_up or ":X" in dev_up or dev_up.startswith("X") or "/-X" in dev_up)
                if not is_conn:
                    continue

                if dev not in connectors_map:
                    clean_code = clean_device_code(dev)
                    m_sys = re.search(r"(=[A-Za-z0-9_]+)", dev)
                    sys_code = m_sys.group(1) if m_sys else ""
                    m_loc = re.search(r"(\+[A-Za-z0-9_]+)", dev)
                    loc_code = m_loc.group(1) if m_loc else ""

                    sys_desc = glossary.get(sys_code, {}).get("desc_pl", "") if sys_code else ""
                    loc_desc = glossary.get(loc_code, {}).get("desc_pl", "") if loc_code else ""

                    connectors_map[dev] = {
                        "device_code": dev,
                        "device_clean": clean_code,
                        "system": sys_code,
                        "location": loc_code,
                        "system_desc": sys_desc,
                        "location_desc": loc_desc,
                        "article_number": "",
                        "supplier": "",
                        "description": "",
                        "image_url": "",
                        "pins": defaultdict(list)
                    }

                pin_entry = {
                    "wire_number": w_num,
                    "signal": sig,
                    "signal_name": (r["signal_name"] or "").strip(),
                    "wire_color": w_col,
                    "cross_section": w_cs,
                    "wire_type": w_type,
                    "target_device": target_dev,
                    "target_pin": target_pin,
                    "target_desc": explain_device_code(target_dev, glossary, lang=lang) if target_dev else ""
                }
                existing = connectors_map[dev]["pins"][pin]
                dup = next((e for e in existing
                            if e["wire_number"] == w_num and e["target_device"] == target_dev
                            and e["target_pin"] == target_pin), None)
                if dup is None:
                    existing.append(pin_entry)
                else:
                    # Ten sam przewód opisany w innym pliku projektu — dopełnij brakujące pola
                    for fld in ("signal", "signal_name", "wire_color", "cross_section", "wire_type"):
                        if not dup[fld] and pin_entry[fld]:
                            dup[fld] = pin_entry[fld]

    # Skojarz z artykułami z BOM — najpierw po dokładnym device_code,
    # bo połówki złącza (X26 / X26') mają rozdzielone pozycje w BOM
    if bom_proj_ids and connectors_map:
        ph_bom = ",".join("?" for _ in bom_proj_ids)
        cur.execute(f"""
            SELECT d.device_code, d.device_clean, d.function,
                   i.article_number, i.supplier, i.description, i.local_image, i.category
            FROM zuken_bom_devices d
            JOIN zuken_bom_items i ON d.bom_item_id = i.id
            WHERE i.project_id IN ({ph_bom}) ORDER BY d.id;
        """, bom_proj_ids)
        by_code = {}
        by_clean = {}
        for br in cur.fetchall():
            if br["device_code"]:
                by_code.setdefault(br["device_code"], br)
            if br["device_clean"]:
                by_clean.setdefault(br["device_clean"], []).append(br)

        def _bom_row_for(dev_code, dev_clean):
            if dev_code in by_code:
                return by_code[dev_code]
            cands = by_clean.get(dev_clean) or by_clean.get((dev_code or "").lstrip("=+-:")) or []
            if not cands:
                return None
            sfx = (dev_code or "").split("-")[-1]
            same = [r for r in cands if (r["device_code"] or "").split("-")[-1] == sfx]
            return same[0] if same else cands[0]

        for k, cdata in connectors_map.items():
            if cdata["article_number"]:
                continue
            br = _bom_row_for(k, cdata["device_clean"])
            if br:
                cdata["article_number"] = br["article_number"]
                cdata["supplier"] = br["supplier"]
                cdata["description"] = br["description"]
                img = find_local_component_image(br["article_number"])
                cdata["image_url"] = img or ""

    conn_inserts = []
    for dev_code, cdata in connectors_map.items():
        sorted_pins = []
        for p_key in sorted(cdata["pins"].keys(), key=_natural_sort_key):
            sorted_pins.append({
                "pin": p_key,
                "connections": cdata["pins"][p_key]
            })

        conn_inserts.append((
            ps_code,
            cdata["device_code"],
            cdata["device_clean"],
            cdata["system"],
            cdata["location"],
            cdata["system_desc"],
            cdata["location_desc"],
            cdata["article_number"],
            cdata["supplier"],
            cdata["description"],
            cdata["image_url"],
            len(sorted_pins),
            json.dumps(sorted_pins, ensure_ascii=False)
        ))

    if conn_inserts:
        cur.executemany("""
            INSERT INTO zuken_ps_connectors (
                ps_code, device_code, device_clean, system, location, system_desc, location_desc,
                article_number, supplier, description, image_url, pin_count, pins_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """, conn_inserts)

    # ═══════════════════════════════════════════════════════════════
    # 2. GENEROWANIE ZESTAWU BEZPIECZNIKÓW
    # ═══════════════════════════════════════════════════════════════
    fuses_map = {}

    if bom_proj_ids:
        ph_bom = ",".join("?" for _ in bom_proj_ids)
        cur.execute(f"""
            SELECT DISTINCT i.article_number, i.supplier, i.description, d.device_code, d.device_clean, d.function
            FROM zuken_bom_items i
            JOIN zuken_bom_devices d ON d.bom_item_id = i.id
            WHERE i.project_id IN ({ph_bom})
              AND (i.category = 'Bezpiecznik' OR i.description LIKE '%fuse%' OR i.description LIKE '%bezpiecz%')
              AND i.description NOT LIKE '%fuse box%' AND i.description NOT LIKE '%gniazdo%' AND i.description NOT LIKE '%terminal%' ORDER BY 1, 2, 3, 4, 5, 6;
        """, bom_proj_ids)
        fuse_rows = cur.fetchall()

        for fr in fuse_rows:
            d_code = fr["device_code"].strip()
            if not d_code or d_code in fuses_map:
                continue

            desc = fr["description"] or ""
            m_rating = re.search(r"(\d+(?:[,\.]\d+)?\s*A)", desc, re.IGNORECASE)
            rating = m_rating.group(1).replace(" ", "") if m_rating else ""

            m_type = re.search(r"\b(MEGA|MIDI|MINI|MAXI|UNI|ATO|UNIVAL)\b", desc, re.IGNORECASE)
            fuse_type = m_type.group(1).upper() if m_type else "UNI"

            clean_num = re.search(r"F(\d+)", d_code)
            holder_candidate = ""
            box_candidate = ""
            if clean_num:
                f_num = clean_num.group(1)
                holder_candidate = re.sub(r"-F\d+", f"-FH{f_num}", d_code)

            m_sys = re.search(r"(=[A-Za-z0-9_]+)", d_code)
            sys_code = m_sys.group(1) if m_sys else ""
            m_loc = re.search(r"(\+[A-Za-z0-9_]+)", d_code)
            loc_code = m_loc.group(1) if m_loc else ""

            circuits_found = set()
            details = []
            if conn_proj_ids:
                search_devs = [d_code]
                if holder_candidate:
                    search_devs.append(holder_candidate)
                ph_devs = ",".join("?" for _ in search_devs)
                ph_conn = ",".join("?" for _ in conn_proj_ids)
                cur.execute(f"""
                    SELECT project_id, signal, signal_name, wire_number, wire_color, cross_section, length, to_device, to_pin, from_device, from_pin
                    FROM zuken_connections
                    WHERE (from_device IN ({ph_devs}) OR to_device IN ({ph_devs}))
                      AND project_id IN ({ph_conn})
                    ORDER BY id;
                """, search_devs + search_devs + conn_proj_ids)
                details_seen = {}
                circuits_map = {}   # numer przewodu (lub sygnał) -> nazwa sygnału
                for conn_row in cur.fetchall():
                    wn, s = _norm_sig_wire(conn_row)
                    fd = conn_row["from_device"]
                    td = conn_row["to_device"]
                    target = td if fd in search_devs else fd

                    if target and not (wn or s or (conn_row["wire_color"] or "").strip()
                                       or (conn_row["cross_section"] or "").strip() or (conn_row["length"] or "").strip()):
                        # "Ślepy" zapis bez żadnych danych przewodu — artefakt schematu
                        continue

                    ckey = wn or s
                    if ckey:
                        if ckey not in circuits_map:
                            circuits_map[ckey] = s
                        elif s and not circuits_map[ckey]:
                            circuits_map[ckey] = s
                    if target:
                        dkey = (target, wn)
                        if dkey not in details_seen:
                            details_seen[dkey] = {
                                "target": target,
                                "target_desc": explain_device_code(target, glossary, lang=lang),
                                "signal": s,
                                "signal_name": (conn_row["signal_name"] or "").strip(),
                                "wire": wn
                            }
                            details.append(details_seen[dkey])
                        elif not details_seen[dkey]["signal"] and s:
                            details_seen[dkey]["signal"] = s

                for ckey, s_val in circuits_map.items():
                    if s_val and not s_val.isdigit():
                        circuits_found.add(s_val)
                    elif ckey:
                        circuits_found.add(zsmsg("wireN", lang, v=ckey))

            circuits_str = ", ".join(sorted(circuits_found)) if circuits_found else (fr["function"] or zsmsg("installCircuit", lang))

            fuses_map[d_code] = {
                "device_code": d_code,
                "device_clean": clean_device_code(d_code),
                "rating": rating,
                "fuse_type": fuse_type,
                "article_number": fr["article_number"],
                "supplier": fr["supplier"],
                "description": desc,
                "holder_code": holder_candidate,
                "box_code": box_candidate,
                "system": sys_code,
                "location": loc_code,
                "circuits": circuits_str,
                "details": details
            }

    fuse_inserts = [
        (
            ps_code,
            fdata["device_code"],
            fdata["device_clean"],
            fdata["rating"],
            fdata["fuse_type"],
            fdata["article_number"],
            fdata["supplier"],
            fdata["description"],
            fdata["holder_code"],
            fdata["box_code"],
            fdata["system"],
            fdata["location"],
            fdata["circuits"],
            json.dumps(fdata["details"], ensure_ascii=False)
        )
        for fdata in sorted(fuses_map.values(), key=lambda x: _natural_sort_key(x["device_clean"]))
    ]

    if fuse_inserts:
        cur.executemany("""
            INSERT INTO zuken_ps_fuses (
                ps_code, device_code, device_clean, rating, fuse_type, article_number,
                supplier, description, holder_code, box_code, system, location,
                circuits, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """, fuse_inserts)

    _populate_ps_box_fuses(cur, ps_code)

    # ═══════════════════════════════════════════════════════════════
    # 3. GENEROWANIE ZESTAWU PRZEKAŹNIKÓW
    # ═══════════════════════════════════════════════════════════════
    relays_map = {}

    if bom_proj_ids:
        ph_bom = ",".join("?" for _ in bom_proj_ids)
        cur.execute(f"""
            SELECT DISTINCT i.article_number, i.supplier, i.description, d.device_code, d.device_clean, d.function
            FROM zuken_bom_items i
            JOIN zuken_bom_devices d ON d.bom_item_id = i.id
            WHERE i.project_id IN ({ph_bom})
              AND (i.category = 'Przekaźnik' OR i.description LIKE '%relay%' OR i.description LIKE '%przeka%'
                   OR i.description LIKE '%stycznik%' OR d.device_code LIKE '%-K%' OR d.device_code LIKE '%REL-X%') ORDER BY 1, 2, 3, 4, 5, 6;
        """, bom_proj_ids)
        relay_rows = cur.fetchall()

        # Pomiń aparaty z pseudo-systemu "=BOM", jeśli to samo urządzenie
        # (identyczna część kodu +LOKALIZACJA-APARAT) występuje pod właściwym systemem
        def _dev_suffix(code):
            m = re.match(r"^=[A-Za-z0-9_]+(.*)$", code or "")
            return (m.group(1) if m else (code or "")).rstrip("'\"").strip()

        non_bom_suffixes = {
            _dev_suffix(rr["device_code"])
            for rr in relay_rows
            if rr["device_code"] and not rr["device_code"].strip().startswith("=BOM")
        }

        for rr in relay_rows:
            d_code = rr["device_code"].strip()
            if not d_code or d_code in relays_map:
                continue
            if d_code.startswith("=BOM") and _dev_suffix(d_code) in non_bom_suffixes:
                continue
            # splice z kodem -K (np. =CAB+FSI-Kl.15 "Kl.15 EK1 Splice")
            # to rozgałęźnik, nie przekaźnik
            if re.search(r"splice|rozga", (rr["description"] or ""),
                         re.IGNORECASE):
                continue

            func = rr["function"] or ""
            desc = rr["description"] or ""
            art = rr["article_number"] or ""
            sup = rr["supplier"] or ""

            m_sys = re.search(r"(=[A-Za-z0-9_]+)", d_code)
            sys_code = m_sys.group(1) if m_sys else ""
            m_loc = re.search(r"(\+[A-Za-z0-9_]+)", d_code)
            loc_code = m_loc.group(1) if m_loc else ""

            contacts = []
            if conn_proj_ids:
                ph_conn = ",".join("?" for _ in conn_proj_ids)
                # Wiersze z formatu CON najpierw — zawierają nazwy sygnałów i jednostki (mm²)
                con_prio = ""
                con_params = ()
                if con_format_ids:
                    ph_cfmt = ",".join("?" for _ in con_format_ids)
                    con_prio = f"ORDER BY CASE WHEN project_id IN ({ph_cfmt}) THEN 0 ELSE 1 END, id"
                    con_params = tuple(con_format_ids)
                cur.execute(f"""
                    SELECT project_id, from_pin, to_pin, signal, signal_name, wire_number, wire_color,
                           cross_section, wire_type, length, cable_name, to_device, from_device
                    FROM zuken_connections
                    WHERE (from_device = ? OR to_device = ?) AND project_id IN ({ph_conn})
                    {con_prio or "ORDER BY id"};
                """, (d_code, d_code) + tuple(conn_proj_ids) + con_params)

                relay_std_pins = {"30", "85", "86", "87", "87A", "87B"}
                pin_map = {}      # pin gniazda -> (styk przekaźnika, nazwa sygnału)
                raw_contacts = []
                for cr in cur.fetchall():
                    is_from = ((cr["from_device"] or "").strip() == d_code)
                    pin = (cr["from_pin"] if is_from else cr["to_pin"] or "").strip()
                    target = (cr["to_device"] if is_from else cr["from_device"] or "").strip()
                    target_p = (cr["to_pin"] if is_from else cr["from_pin"] or "").strip()
                    w_num, sig = _norm_sig_wire(cr)

                    if not target:
                        # Wiersz mapowania pinu gniazda na styk przekaźnika (np. "X145:2 -> :30")
                        if target_p.upper() in relay_std_pins:
                            pin_map[pin] = (target_p, sig)
                        continue
                    c_len = (cr["length"] or "").strip()
                    try:
                        c_len = str(int(round(float(c_len))))
                    except (ValueError, TypeError):
                        pass
                    c_col = (cr["wire_color"] or "").strip()
                    c_cs = (cr["cross_section"] or "").strip()
                    c_type = (cr["wire_type"] or "").strip()
                    if not (w_num or sig or c_col or c_cs or c_len or c_type):
                        # "Ślepy" zapis bez żadnych danych przewodu — artefakt schematu
                        continue
                    raw_contacts.append({
                        "pin": pin, "target": target, "target_pin": target_p,
                        "wire_number": w_num, "signal": sig,
                        "signal_name": (cr["signal_name"] or "").strip(),
                        "wire_color": c_col,
                        "cross_section": c_cs,
                        "wire_type": c_type,
                        "length": c_len
                    })

                # Scal ten sam fizyczny przewód opisany w kilku plikach projektu
                seen_contacts = {}
                for rc in raw_contacts:
                    if not rc["pin"]:
                        continue
                    key = (rc["pin"], rc["target"], rc["target_pin"], rc["wire_number"])
                    if key in seen_contacts:
                        for fld in ("signal", "signal_name", "wire_color", "cross_section", "wire_type", "length"):
                            if not seen_contacts[key][fld] and rc[fld]:
                                seen_contacts[key][fld] = rc[fld]
                        continue
                    relay_pin, map_sig = pin_map.get(rc["pin"], ("", ""))
                    if not rc["signal"] and map_sig:
                        rc["signal"] = map_sig
                    rp = (relay_pin or rc["pin"]).upper()
                    if rp in ["85", "86"]:
                        role = "Cewka (Coil 85/86)"
                    elif rp == "30":
                        role = "Zasilanie (Common 30)"
                    elif rp == "87":
                        role = "Styk zwierny (NO 87)"
                    elif rp in ["87A", "87B"]:
                        role = "Styk rozwierny (NC 87a)"
                    else:
                        role = "Styk roboczy"
                    entry = {
                        "pin": rc["pin"],
                        "relay_pin": relay_pin,
                        "role": role,
                        "signal": rc["signal"],
                        "signal_name": rc["signal_name"],
                        "wire_number": rc["wire_number"],
                        "wire_color": rc["wire_color"],
                        "cross_section": rc["cross_section"],
                        "wire_type": rc["wire_type"],
                        "length": rc["length"],
                        "target_device": rc["target"],
                        "target_pin": rc["target_pin"],
                        "target_desc": explain_device_code(rc["target"], glossary, lang=lang) if rc["target"] else ""
                    }
                    seen_contacts[key] = entry
                    contacts.append(entry)

            relay_pin_order = {"30": 0, "85": 1, "86": 2, "87": 3, "87A": 4, "87B": 4}
            contacts.sort(key=lambda c: (
                relay_pin_order.get((c["relay_pin"] or c["pin"]).upper(), 9),
                _natural_sort_key(c["pin"]),
                _natural_sort_key(c["target_device"] or "")
            ))
            relay_type_name = f"{sup} {desc}".strip() if sup else desc

            relays_map[d_code] = {
                "device_code": d_code,
                "device_clean": clean_device_code(d_code),
                "function": func or zsmsg("relayCtrl", lang),
                "relay_type": relay_type_name,
                "article_number": art,
                "supplier": sup,
                "description": desc,
                "socket_code": d_code if "REL-X" in d_code or "BSI-X" in d_code else "",
                "system": sys_code,
                "location": loc_code,
                "contacts": contacts
            }

    relay_inserts = [
        (
            ps_code,
            rdata["device_code"],
            rdata["device_clean"],
            rdata["function"],
            rdata["relay_type"],
            rdata["article_number"],
            rdata["supplier"],
            rdata["description"],
            rdata["socket_code"],
            rdata["system"],
            rdata["location"],
            json.dumps(rdata["contacts"], ensure_ascii=False)
        )
        for rdata in sorted(relays_map.values(), key=lambda x: _natural_sort_key(x["device_clean"]))
    ]

    if relay_inserts:
        cur.executemany("""
            INSERT INTO zuken_ps_relays (
                ps_code, device_code, device_clean, function, relay_type, article_number,
                supplier, description, socket_code, system, location, contacts_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """, relay_inserts)

        # styczniki mocy bez styków w raporcie (WM V231: szpilki -RT na
        # stykach 5/5b + złącze cewki -X) — kontakty z geometrii etykiet
        # PDF; mapa czyta dopiero co wstawione wiersze z pustymi stykami
        try:
            _adj0 = _wire_adjacency(cur, conn_proj_ids or [])
            _rel_geo = _relay_geometry_map(
                cur, _adj0, ps_code,
                _device_function_map(cur, bom_proj_ids),
                _device_bom_name_map(cur, bom_proj_ids))
        except Exception:
            _rel_geo = {}
        for _rgd in cur.execute("""
                SELECT device_code, device_clean, contacts_json
                FROM zuken_ps_relays
                WHERE ps_code = ?
                  AND (contacts_json IS NULL OR contacts_json IN ('', '[]')) ORDER BY id;
                """, (ps_code,)).fetchall():
            _rg = _rel_geo.get(_rgd["device_clean"] or "") or {}
            _gcont = []
            _pins = _rg.get("pins") or ("5", "5b")
            for _si, _rt in enumerate(_rg.get("studs") or []):
                if not _rt:
                    continue
                _w = cur.execute("""
                    SELECT signal, signal_name, wire_number
                    FROM zuken_connections
                    WHERE (from_device = ? OR to_device = ?)
                      AND (signal <> '' OR signal_name <> ''
                           OR wire_number <> '')
                    ORDER BY id
                    LIMIT 1;
                    """, (_rt, _rt)).fetchone()
                _gcont.append({
                    "pin": "",
                    "relay_pin": _pins[_si] if _si < len(_pins) else "5",
                    "role": "Styk roboczy",
                    "signal": (_w["signal"] if _w else "") or "",
                    "signal_name": (_w["signal_name"] if _w else "") or "",
                    "wire_number": (_w["wire_number"] if _w else "") or "",
                    "wire_color": "", "cross_section": "",
                    "wire_type": "", "length": "",
                    "target_device": _rt, "target_pin": "1",
                    "target_desc": explain_device_code(
                        _rt, glossary, lang=lang)})
            _cdev = _rg.get("coil_dev")
            if _cdev:
                # gniazdo cewki: osobny wpis na pin (pin 1 = szyna
                # wspólna z okablowaniem, pin N = sterowanie)
                _cpin_rows = {}
                for _pr in cur.execute("""
                        SELECT from_device, from_pin, to_device, to_pin,
                               signal, signal_name, wire_number
                        FROM zuken_connections
                        WHERE (from_device = ? OR to_device = ?)
                          AND (signal <> '' OR signal_name <> ''
                               OR wire_number <> '') ORDER BY id;
                        """, (_cdev, _cdev)).fetchall():
                    if _pr["from_device"] == _cdev:
                        _cp = _pr["from_pin"]
                        _oth = _pr["to_device"]
                        _op = _pr["to_pin"]
                    else:
                        _cp = _pr["to_pin"]
                        _oth = _pr["from_device"]
                        _op = _pr["from_pin"]
                    if _cp and _cp not in _cpin_rows:
                        _cpin_rows[_cp] = (_pr, _oth, _op)
                if _cpin_rows:
                    for _cp in sorted(_cpin_rows,
                                      key=lambda p: _natural_sort_key(p)):
                        _pr, _oth, _op = _cpin_rows[_cp]
                        _sig = (_pr["signal"] or "")
                        _sname = (_pr["signal_name"] or "")
                        _gnd = (_sig.startswith("999")
                                or "gnd" in _sname.lower()
                                or "masa" in _sname.lower())
                        _gcont.append({
                            "pin": _cp,
                            "relay_pin": "85" if _gnd else "86",
                            "role": "Cewka (Coil 85/86)",
                            "signal": _sig,
                            "signal_name": _sname,
                            "wire_number": _pr["wire_number"] or "",
                            "wire_color": "", "cross_section": "",
                            "wire_type": "", "length": "",
                            "target_device": _oth,
                            "target_pin": _op or "",
                            "target_desc": explain_device_code(
                                _oth, glossary, lang=lang)})
                else:
                    _gcont.append({
                        "pin": "", "relay_pin": "85/86",
                        "role": "Cewka (Coil 85/86)",
                        "signal": "", "signal_name": "", "wire_number": "",
                        "wire_color": "", "cross_section": "",
                        "wire_type": "", "length": "",
                        "target_device": _cdev, "target_pin": "",
                        "target_desc": explain_device_code(
                            _cdev, glossary, lang=lang)})
            if _gcont:
                cur.execute(
                    "UPDATE zuken_ps_relays SET contacts_json = ? "
                    "WHERE ps_code = ? AND device_code = ?",
                    (json.dumps(_gcont, ensure_ascii=False),
                     ps_code, _rgd["device_code"]))

        # Przekaźniki -K bez styków w raporcie i bez symbolu na schemacie
        # (WM V231: okablowane jest gniazdo -X, nie sam wkład -K) —
        # dobierz styki gniazda po wspólnym wyróżniającym tokenie funkcji
        # (K4 'Horning' → X318 'Horning', K5 '…Door contact…' → X155
        # 'Contact Door Relay'). Preferowana ta sama lokalizacja.
        _gen_toks = {"relay", "przekaznik", "przekaźnik", "sterujacy",
                     "sterujący", "socket", "relais"}
        def _func_toks(s):
            return {t for t in re.findall(r"[a-zà-ž]+", (s or "").lower())
                    if len(t) >= 3 and t not in _gen_toks}
        _empty_k = cur.execute("""
            SELECT device_code, device_clean, function, location
            FROM zuken_ps_relays
            WHERE ps_code = ? AND device_clean LIKE 'K%'
              AND (contacts_json IS NULL OR contacts_json IN ('', '[]')) ORDER BY id;
            """, (ps_code,)).fetchall()
        if _empty_k:
            _socks = cur.execute("""
                SELECT device_code, device_clean, function, location,
                       article_number, contacts_json
                FROM zuken_ps_relays
                WHERE ps_code = ? AND device_clean LIKE 'X%'
                  AND contacts_json NOT IN ('', '[]') AND contacts_json IS NOT NULL ORDER BY id;
                """, (ps_code,)).fetchall()
            # przebieg 1: parowanie -K -> gniazdo
            _pairs = []
            _used_socks = set()
            for _ek in sorted(_empty_k,
                              key=lambda r: -len(_func_toks(r["function"]))):
                _et = _func_toks(_ek["function"])
                best = None
                for _sk in _socks:
                    if _sk["device_code"] in _used_socks:
                        continue
                    common = _et & _func_toks(_sk["function"])
                    if not common:
                        continue
                    score = (len(common), _sk["location"] == _ek["location"])
                    if best is None or score > best[0]:
                        best = (score, _sk)
                if best:
                    _pairs.append((_ek, best[1]))
                    _used_socks.add(best[1]["device_code"])
            # przebieg 2: mapa pin->styk per gniazdo z geometrii, potem
            # scalanie po artykule gniazda (komora = ten sam styk
            # przekaźnika — X318/X319/X363 to wszystkie 8JA 003 526-002)
            _schem_row = _ps_fuse_schematic_row(cur, ps_code)
            _sock_rpm, _art_rpm = {}, {}
            for _ek, _sk in _pairs:
                try:
                    _sc = json.loads(_sk["contacts_json"] or "[]")
                except (ValueError, TypeError):
                    _sc = []
                if any(str(c.get("pin") or "").endswith("_2")
                       for c in _sc):
                    _sc = [c for c in _sc
                           if str(c.get("pin") or "").endswith("_2")]
                _rpm = _socket_relay_pinmap(
                    cur, _schem_row, _sk["device_code"],
                    _ek["device_clean"] or "", _sc,
                    sock_art=_sk["article_number"] or "")
                _sock_rpm[_sk["device_code"]] = (_sc, _rpm)
                _art = (_sk["article_number"] or "").strip()
                if _art:
                    _m = _art_rpm.setdefault(_art, {})
                    for _p, _rp in _rpm.items():
                        _m.setdefault(_p, _rp)
            for _ek, _sk in _pairs:
                _scont, _rpm0 = _sock_rpm[_sk["device_code"]]
                _rpm = dict(_art_rpm.get(
                    (_sk["article_number"] or "").strip()) or {})
                _rpm.update(_rpm0)   # geometria własna > mapa artykułu
                if _scont:
                    for c in _scont:
                        rp = _rpm.get(str(c.get("pin") or ""))
                        if not rp:
                            continue
                        c["relay_pin"] = rp
                        if rp in ("85", "86"):
                            c["role"] = "Cewka (Coil 85/86)"
                        elif rp == "30":
                            c["role"] = "Zasilanie (Common 30)"
                        elif rp == "87":
                            c["role"] = "Styk zwierny (NO 87)"
                        elif rp in ("87A", "87B"):
                            c["role"] = "Styk rozwierny (NC 87a)"
                    # domknięcie cewki: pin z masą (GND/999_) bez
                    # etykiety na schemacie dostaje wolny biegun
                    # cewki (85/86) — bez niego obwód cewki nie
                    # powstanie (np. X318/K4 pin 6 → RT119)
                    _coil_used = {
                        str(c.get("relay_pin") or "")
                        for c in _scont} & {"85", "86"}
                    _coil_free = sorted({"85", "86"} - _coil_used)
                    for c in _scont:
                        if not _coil_free:
                            break
                        if str(c.get("relay_pin") or ""):
                            continue
                        _cs = (str(c.get("signal") or "") + " "
                               + str(c.get("signal_name") or "")).lower()
                        if (str(c.get("signal") or "").startswith("999")
                                or "gnd" in _cs or "masa" in _cs):
                            c["relay_pin"] = _coil_free.pop(0)
                            c["role"] = "Cewka (Coil 85/86)"
                    # domknięcie styku: gdy cewka i 30 znane, jedyny
                    # wolny pin roboczy to wyjście 87 (1NO) lub 87a
                    _free_r = {"30", "85", "86", "87", "87A"} - {
                        str(c.get("relay_pin") or "")
                        for c in _scont}
                    for c in _scont:
                        if str(c.get("relay_pin") or ""):
                            continue
                        for _want in ("87", "87A", "30"):
                            if _want in _free_r:
                                c["relay_pin"] = _want
                                _free_r.discard(_want)
                                c["role"] = ("Styk zwierny (NO 87)"
                                             if _want == "87" else
                                             "Styk rozwierny (NC 87a)"
                                             if _want == "87A" else
                                             "Zasilanie (Common 30)")
                                break
                if _scont:
                    cur.execute(
                        "UPDATE zuken_ps_relays SET contacts_json = ?, "
                        "socket_code = ? "
                        "WHERE ps_code = ? AND device_code = ?",
                        (json.dumps(_scont, ensure_ascii=False),
                         _sk["device_code"],
                         ps_code, _ek["device_code"]))

    # ═══════════════════════════════════════════════════════════════
    # 4. ZAPIS W ZUKEN_PS_SUMMARIES
    # ═══════════════════════════════════════════════════════════════
    proj_name = projects[0]["project_name"] if projects else zsmsg("projectN", lang, v=ps_code)
    client_name = projects[0]["client"] if projects else zsmsg("specialClient", lang)
    source_files_list = ", ".join([p["filename"] for p in projects[:4]])

    cur.execute("""
        INSERT INTO zuken_ps_summaries (
            ps_code, project_name, client, connectors_count, fuses_count, relays_count, generated_at, source_files
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(ps_code) DO UPDATE SET
            project_name=excluded.project_name,
            client=excluded.client,
            connectors_count=excluded.connectors_count,
            fuses_count=excluded.fuses_count,
            relays_count=excluded.relays_count,
            generated_at=excluded.generated_at,
            source_files=excluded.source_files;
    """, (
        ps_code,
        proj_name,
        client_name,
        len(conn_inserts),
        len(fuse_inserts),
        len(relay_inserts),
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        source_files_list
    ))

    conn.commit()
    conn.close()

    return {
        "status": "success",
        "ps_code": ps_code,
        "project_name": proj_name,
        "connectors_count": len(conn_inserts),
        "fuses_count": len(fuse_inserts),
        "relays_count": len(relay_inserts),
        "message": f"Wygenerowano zestawienia dla {ps_code}: {len(conn_inserts)} złączy, {len(fuse_inserts)} bezpieczników, {len(relay_inserts)} przekaźników.",
        "message_key": "bomGenSummary",
        "message_params": {"ps": ps_code, "c": len(conn_inserts), "f": len(fuse_inserts), "r": len(relay_inserts)}
    }


def _ps_project_rows(cur, ps_code):
    """Wiersze zuken_projects należące do PS.

    Pierwszeństwo ma manifest Bazy wiedzy (zuken_kb_files): plik leżący
    w folderze PS012056 może nosić numer projektu bazowego PS012055 i nadal
    jest właściwym źródłem dla PS012056. Dopasowanie po ps_codes/nazwie jest
    fallbackiem dla starszych baz bez manifestu. Dla jawnie wybranego PS nie
    wolno wracać do wszystkich projektów — numer złącza (np. X168) powtarza
    się między klientami i fallback sklejał obce wiązki w jeden graf.
    """
    ps = str(ps_code or "").strip().upper()
    if not ps:
        cur.execute("SELECT * FROM zuken_projects ORDER BY id DESC;")
        return [dict(r) for r in cur.fetchall()]

    projects = []
    try:
        kb_rows = cur.execute("""
            SELECT rel_path, kind FROM zuken_kb_files
            WHERE UPPER(TRIM(ps_code)) = ? AND kind IN ('conn', 'bom')
            ORDER BY rel_path;
        """, (ps,)).fetchall()
    except sqlite3.OperationalError:
        kb_rows = []
    filenames = []
    for kr in kb_rows:
        name = os.path.basename((kr["rel_path"] or "").replace("/", os.sep))
        if name and name not in filenames:
            filenames.append(name)
    if filenames:
        ph = ",".join("?" for _ in filenames)
        cur.execute(f"""
            SELECT * FROM zuken_projects
            WHERE filename IN ({ph})
            ORDER BY id DESC;
        """, filenames)
        projects = [dict(r) for r in cur.fetchall()]

    if not projects:
        cur.execute("""
            SELECT * FROM zuken_projects
            WHERE ps_codes LIKE ? OR filename LIKE ?
            ORDER BY id DESC;
        """, (f"%{ps}%", f"%{ps}%"))
        projects = [dict(r) for r in cur.fetchall()]
    return projects


def _ps_project_ids(cur, ps_code):
    """ID projektów Zuken powiązanych z PS: (ids połączeń, ids BOM)."""
    projects = _ps_project_rows(cur, ps_code)
    conn_ids = [r["id"] for r in projects if "bom" not in (r["filename"] or "").lower()]
    bom_ids = [r["id"] for r in projects if "bom" in (r["filename"] or "").lower()]
    return conn_ids, bom_ids


_PATCH_CACHE = {}


def _invalidate_patch_caches():
    """Po zmianie łatek (schema_audit): zrzuć cache zależne od grafu."""
    _PATCH_CACHE.clear()
    _FUSE_RAILS_CACHE.clear()
    _FUSE_LIST_CACHE.clear()
    _BAT_STUDS_CACHE.clear()
    _DEV_STUDS_CACHE.clear()
    _WIRE_LBL_CACHE.clear()


def _active_patches(cur, ps_code, kind):
    """Aktywne łatki danego rodzaju dla PS: [(id, payload_dict)]."""
    key = ((ps_code or "").upper(), kind)
    if key in _PATCH_CACHE:
        return _PATCH_CACHE[key]
    out = []
    try:
        for r in cur.execute("""SELECT id, payload FROM zuken_data_patches
                                WHERE ps_code = ? AND kind = ? AND status = 'active'
                                ORDER BY id;""", key):
            try:
                out.append((r[0], json.loads(r[1] or "{}")))
            except (ValueError, TypeError):
                continue
    except sqlite3.OperationalError:
        out = []
    _PATCH_CACHE[key] = out
    return out


def _ps_codes_for_projects(cur, conn_proj_ids):
    ph = ",".join("?" for _ in conn_proj_ids)
    codes = set()
    for r in cur.execute(f"SELECT ps_codes FROM zuken_projects WHERE id IN ({ph});", list(conn_proj_ids)):
        for c in re.split(r"[\s,;]+", (r[0] or "").upper()):
            if c:
                codes.add(c)
    return sorted(codes)


def _wire_adjacency(cur, conn_proj_ids, with_patches=True):
    """Graf sąsiedztwa pinów z raportu połączeń:
    {(device, pin): {(device, pin): wiersz_połączenia}} — nieskierowany.
    with_patches: dokłada aktywne łatki 'connection' (zuken_data_patches)
    jako zwykłe wiersze (kolumna patch_id != NULL; surowe = NULL)."""
    adj = {}
    if not conn_proj_ids:
        return adj
    ph = ",".join("?" for _ in conn_proj_ids)
    params = list(conn_proj_ids)
    patch_sql = ""
    if with_patches:
        try:
            codes = _ps_codes_for_projects(cur, conn_proj_ids)
            has = codes and cur.execute(
                f"SELECT 1 FROM zuken_data_patches WHERE kind='connection' AND status='active' "
                f"AND ps_code IN ({','.join('?' for _ in codes)}) LIMIT 1;", codes).fetchone()
        except sqlite3.OperationalError:
            has = None
        if has:
            patch_sql = f"""
        UNION ALL
        SELECT json_extract(payload, '$.from_device'), json_extract(payload, '$.from_pin'),
               json_extract(payload, '$.to_device'), json_extract(payload, '$.to_pin'),
               COALESCE(json_extract(payload, '$.signal'), 'PATCH #' || id),
               json_extract(payload, '$.signal_name'), json_extract(payload, '$.wire_number'),
               json_extract(payload, '$.wire_color'), json_extract(payload, '$.cross_section'),
               COALESCE(json_extract(payload, '$.wire_type'), 'PATCH'),
               json_extract(payload, '$.length'), id
        FROM zuken_data_patches
        WHERE kind = 'connection' AND status = 'active'
          AND ps_code IN ({','.join('?' for _ in codes)})"""
            params += codes
    cur.execute(f"""
        SELECT from_device, from_pin, to_device, to_pin,
               signal, signal_name, wire_number, wire_color, cross_section, wire_type, length,
               NULL AS patch_id
        FROM zuken_connections
        WHERE project_id IN ({ph}){patch_sql};
    """, params)

    def _richness(r):
        return sum(1 for k in ("wire_number", "signal", "signal_name", "wire_color",
                               "cross_section", "wire_type", "length")
                   if (r[k] or "").strip())

    rows = []
    wired = set()
    for r in cur.fetchall():
        a = ((r["from_device"] or "").strip(), (r["from_pin"] or "").strip())
        b = ((r["to_device"] or "").strip(), (r["to_pin"] or "").strip())
        if not a[0] or not b[0]:
            continue
        rows.append((a, b, r))
        if _richness(r):
            wired.update((a, b))

    def _mates(a, b):
        ca = (clean_device_code(a[0]) or a[0]).rstrip("'")
        return ca == (clean_device_code(b[0]) or b[0]).rstrip("'")

    for a, b, r in rows:
        # "Ślepy" wiersz (bez danych przewodu) między pinami, które mają
        # własne przewody, to przynależność do sieci z eksportu E3 (gwiazda
        # wszystkich pinów GND wokół jednego pinu), a nie fizyczne połączenie
        # — skracałby ścieżkę i gubił właściwy przewód (X194 -> 999_78 -> U31).
        if not _richness(r) and a in wired and b in wired and not _mates(a, b):
            adj.setdefault(a, {})
            adj.setdefault(b, {})
            continue
        na = adj.setdefault(a, {})
        nb = adj.setdefault(b, {})
        prev = na.get(b)
        if prev is None or _richness(r) > _richness(prev):
            na[b] = r
            nb[a] = r
    return adj


_PASSTHROUGH_DEV_RE = re.compile(r"^(X|SP|XS)\d", re.IGNORECASE)


def _wire_net_paths(adj, start_node, banned=(), max_nodes=400, max_ends=24, pass_fn=None):
    """BFS po sieci połączeń od start_node: przechodzi przez złącza (-X) i
    rozgałęźniki (-SP), zatrzymuje się na urządzeniach końcowych i liściach.
    Zwraca [((device, pin), path)] — path to lista krawędzi
    [(from_node, to_node, wiersz)] od start_node do końca (najkrótsza).
    pass_fn(node) -> bool pozwala nadpisać regułę urządzeń przechodnich."""
    if start_node not in adj:
        return []
    is_pass = pass_fn or (
        lambda nd: bool(_PASSTHROUGH_DEV_RE.match(clean_device_code(nd[0]) or "")))
    visited = set(banned) | {start_node}
    parent = {start_node: None}
    queue = deque([start_node])
    ends = []
    def _relay_of(row):
        return (row.get("_relay_dev") or "") if isinstance(row, dict) \
            and row.get("_internal") == "relay" else ""

    while queue and len(visited) <= max_nodes and len(ends) < max_ends:
        node = queue.popleft()
        # styki jednego przekaźnika nie przewodzą szeregowo (87 -> 30 -> 87a):
        # po krawędzi styku nie wchodzimy od razu w kolejny styk tego samego
        prev_rd = _relay_of(adj[parent[node]][node]) if parent.get(node) is not None else ""
        nbrs = [n for n in adj.get(node, {}) if n not in visited
                and not (prev_rd and _relay_of(adj[node][n]) == prev_rd)]
        if node != start_node and not (nbrs and is_pass(node)):
            ends.append(node)
            continue
        for n in nbrs:
            visited.add(n)
            parent[n] = node
        queue.extend(nbrs)
    out = []
    for node in ends:
        path = []
        cur_n = node
        while parent.get(cur_n) is not None:
            p = parent[cur_n]
            path.append((p, cur_n, adj[p][cur_n]))
            cur_n = p
        path.reverse()
        out.append((node, path))
    out.sort(key=lambda e: _natural_sort_key(
        (clean_device_code(e[0][0]) or e[0][0]) + ":" + (e[0][1] or "")))
    return out


def _wire_far_ends(adj, dev, pin, target_dev, target_pin, max_nodes=300, max_ends=8):
    """Końce przewodu patrząc od strony celu: idziemy grafem połączeń przez
    złącza (-X) i rozgałęźniki (-SP) aż do końcowych urządzeń — do diagnostyki
    'gdzie zginął sygnał'. Zwraca listę ((device, pin), path)."""
    start = (dev or "", pin or "")
    node0 = (target_dev or "", target_pin or "")
    return _wire_net_paths(adj, node0, banned={start},
                           max_nodes=max_nodes, max_ends=max_ends)


def _device_function_map(cur, bom_proj_ids):
    """device_code/device_clean -> funkcja urządzenia z BOM (np. 'OXP3 LEWA').
    Klucz device_clean używany tylko gdy jednoznaczny."""
    by_code = {}
    if not bom_proj_ids:
        return {}
    ph = ",".join("?" for _ in bom_proj_ids)
    cur.execute(f"""
        SELECT d.device_code, d.device_clean, d.function
        FROM zuken_bom_devices d
        JOIN zuken_bom_items i ON d.bom_item_id = i.id
        WHERE i.project_id IN ({ph}) AND d.function IS NOT NULL AND d.function != '' ORDER BY d.id;
    """, bom_proj_ids)
    clean_codes = {}
    for r in cur.fetchall():
        func = (r["function"] or "").strip()
        if not func:
            continue
        by_code.setdefault(r["device_code"], func)
        clean_codes.setdefault(r["device_clean"], set()).add(r["device_code"])
    for clean, codes in clean_codes.items():
        if len(codes) == 1 and clean not in by_code:
            by_code[clean] = by_code[next(iter(codes))]
    return by_code


def _device_bom_name_map(cur, bom_proj_ids):
    """device_clean -> opis pozycji BOM (np. 'Intercom Wolfelec').
    Uzywane jako fallback, gdy function jest puste — urzadzenia =BOM-Axxx
    (moduly/odbiorniki) maja nazwe tylko w opisie pozycji."""
    out = {}
    if not bom_proj_ids:
        return out
    ph = ",".join("?" for _ in bom_proj_ids)
    for r in cur.execute(f"""
        SELECT d.device_clean, i.description
        FROM zuken_bom_devices d
        JOIN zuken_bom_items i ON d.bom_item_id = i.id
        WHERE i.project_id IN ({ph})
          AND COALESCE(TRIM(i.description), '') != '' ORDER BY d.id;
    """, bom_proj_ids):
        clean = (r["device_clean"] or "").strip()
        desc = (r["description"] or "").strip()
        if clean and desc and clean not in out:
            out[clean] = desc[:80]
    return out


_SPLICE_BOM_RE = re.compile(
    r"splice|rozgał[eę]ź|spleiß|verzweig", re.IGNORECASE)


def _splice_bom_devices(cur, bom_proj_ids):
    """Zbiór device_code urządzeń-łączeń (splice) z BOM projektu."""
    out = set()
    if not bom_proj_ids:
        return out
    ph = ",".join("?" for _ in bom_proj_ids)
    for r in cur.execute(f"""
        SELECT d.device_code
        FROM zuken_bom_devices d
        JOIN zuken_bom_items i ON d.bom_item_id = i.id
        WHERE i.project_id IN ({ph})
          AND (i.description LIKE '%splice%' OR i.article_number LIKE '%splice%'
               OR i.description LIKE '%rozgał%' OR i.description LIKE '%spleiß%'
               OR i.description LIKE '%verzweig%') ORDER BY d.id;
    """, bom_proj_ids):
        code = (r["device_code"] or "").strip()
        if code:
            out.add(code)
    return out


def _wire_hop(fdev, fpin, tdev, tpin, row):
    """Jeden przeskok ścieżki sygnału z atrybutami przewodu z krawędzi grafu."""
    def _g(k):
        v = row.get(k) if isinstance(row, dict) else (row[k] if row else "")
        return (v or "").strip()
    ln = _g("length")
    if ln == "0":
        ln = ""
    elif ln:
        try:
            ln = str(int(round(float(ln))))
        except (ValueError, TypeError):
            pass
    return {
        "from": fdev or "", "from_pin": fpin or "",
        "to": tdev or "", "to_pin": tpin or "",
        "from_clean": clean_device_code(fdev) or (fdev or ""),
        "to_clean": clean_device_code(tdev) or (tdev or ""),
        "signal": _g("signal"), "signal_name": _g("signal_name"),
        "wire_number": _g("wire_number"),
        "wire_color": _g("wire_color"), "cross_section": _g("cross_section"),
        "wire_type": _g("wire_type"), "length": ln,
        "internal": (row.get("_internal") or "") if isinstance(row, dict) else "",
        "internal_label": (row.get("_internal_label") or "") if isinstance(row, dict) else "",
        "batt_pin": (row.get("_batt_pin") or "") if isinstance(row, dict) else "",
        "batt_name": (row.get("_batt_name") or "") if isinstance(row, dict) else "",
        "bar_holder": (row.get("_bar_holder") or "") if isinstance(row, dict) else "",
        "relay_dev": (row.get("_relay_dev") or "") if isinstance(row, dict) else "",
        "pin_names": (row.get("_pin_names") or {}) if isinstance(row, dict) else {},
        "patched": _row_patch_id(row),
    }


def _row_patch_id(row):
    """ID łatki (zuken_data_patches) dla wiersza krawędzi z nakładki; 0 = surowy."""
    try:
        if isinstance(row, dict):
            return int(row.get("patch_id") or 0)
        if row is not None and "patch_id" in row.keys():
            return int(row["patch_id"] or 0)
    except (TypeError, ValueError):
        pass
    return 0


def _annotate_wire_far_end(entry, dev, pin, adj, glossary, dev_funcs, lang="pl"):
    """Dopisuje do wpisu przewodu 'far_ends' — końcowe urządzenia za złączami,
    oraz uzupełnia 'length' z wiersza krawędzi grafu, gdy brak."""
    td = (entry.get("target_device") or "").strip()
    tp = (entry.get("target_pin") or "").strip()
    if not td:
        return
    node_a = (dev or "", pin or "")
    edge_row = adj.get(node_a, {}).get((td, tp))
    if edge_row is not None and not (entry.get("length") or "").strip():
        e_len = (edge_row["length"] or "").strip()
        if e_len and e_len != "0":
            try:
                e_len = str(int(round(float(e_len))))
            except (ValueError, TypeError):
                pass
            entry["length"] = e_len
    ends = _wire_far_ends(adj, dev, pin, td, tp)
    out = []
    for (ed, ep), path in ends:
        if (ed, ep) == (td, tp):
            continue  # cel bezpośredni sam jest końcem — bez powtarzania
        clean = clean_device_code(ed) or ed
        hops = []
        first_row = adj.get(node_a, {}).get((td, tp))
        hops.append(_wire_hop(dev, pin, td, tp, first_row))
        for (a, b, row) in path:
            hops.append(_wire_hop(a[0], a[1], b[0], b[1], row))
        out.append({
            "device": ed,
            "pin": ep,
            "clean": clean,
            "function": dev_funcs.get(ed) or dev_funcs.get(clean) or "",
            "desc": explain_device_code(ed, glossary, lang=lang) or "",
            "path": hops
        })
    if out:
        entry["far_ends"] = out[:8]


def _trace_signal_net_impl(ps_code, query, lang="pl"):
    """Śledzenie sygnału dla asystenta: zapytanie 'X429', 'X429:3',
    'X429 pin 3', 'RT94', '=BOX+TWR-RT94:1' -> pełne sieci połączeń
    z końcami i ścieżkami (hopy z numerem/kolorem/przekrojem/długością)."""
    init_zuken_tables()
    q = (query or "").strip()
    dev_q = pin_q = ""
    mp = re.match(r"^(.+?)\s*(?::|\s+pin\s*|\s+pin|\s+)(\d+[A-Za-z']*)\s*$", q, re.IGNORECASE)
    if mp:
        dev_q, pin_q = mp.group(1).strip(), mp.group(2).strip()
    else:
        dev_q = q
    if "-" in dev_q:
        dev_q = dev_q.rsplit("-", 1)[-1]
    dev_q = dev_q.strip().upper()
    if not dev_q:
        return {"ok": False, "nets": []}

    conn = get_db()
    cur = conn.cursor()
    conn_ids, bom_ids = _ps_project_ids(cur, ps_code)
    adj = _wire_adjacency(cur, conn_ids)
    glossary = get_glossary_dict()
    dev_funcs = _device_function_map(cur, bom_ids)
    conn.close()

    # Urządzenia w grafie pasujące do zapytania (po czystym kodzie)
    dev_nodes = {}
    for (ndev, npin) in adj.keys():
        c = (clean_device_code(ndev) or "").upper()
        if c == dev_q:
            dev_nodes.setdefault(ndev, set()).add(npin)
    if not dev_nodes:
        # fallback: wariant z primem / połączone oznaczenie (np. "FH 12" -> "FH12")
        alt = (dev_q + pin_q).upper() if pin_q else ""
        for (ndev, npin) in adj.keys():
            c = (clean_device_code(ndev) or "").upper()
            if c == dev_q + "'" or (alt and c == alt):
                dev_nodes.setdefault(ndev, set()).add(npin)
        if alt and dev_nodes:
            pin_q = ""
    if not dev_nodes:
        return {"ok": True, "nets": [], "device": dev_q, "pin": pin_q}

    def _end_info(ed, ep, path):
        clean = clean_device_code(ed) or ed
        hops = [_wire_hop(a[0], a[1], b[0], b[1], row) for (a, b, row) in path]
        return {
            "device": ed, "pin": ep, "clean": clean,
            "function": dev_funcs.get(ed) or dev_funcs.get(clean) or "",
            "desc": explain_device_code(ed, glossary, lang=lang) or "",
            "path": hops
        }

    nets = []
    for ndev in sorted(dev_nodes, key=_natural_sort_key):
        pins = sorted(dev_nodes[ndev], key=_natural_sort_key)
        if pin_q:
            matched = [p for p in pins if p.upper() == pin_q.upper()]
            if matched:
                pins = matched  # gdy pin nie istnieje w raporcie — pokaż wszystkie
        for npin in pins[:24]:
            node = (ndev, npin)
            ends = _wire_net_paths(adj, node, max_ends=16)
            seen_e = set()
            end_list = []
            for (ed, ep), path in ends:
                if (ed, ep) == node or (ed, ep) in seen_e:
                    continue
                seen_e.add((ed, ep))
                end_list.append(_end_info(ed, ep, path))
            if not end_list and not adj.get(node):
                continue
            clean = clean_device_code(ndev) or ndev
            nets.append({
                "start_device": ndev, "start_pin": npin, "start_clean": clean,
                "start_function": dev_funcs.get(ndev) or dev_funcs.get(clean) or "",
                "start_desc": explain_device_code(ndev, glossary, lang=lang) or "",
                "ends": end_list
            })
        if len(nets) >= 24:
            break
    return {"ok": True, "device": dev_q, "pin": pin_q, "nets": nets}


# ═══════════════════════════════════════════════════════════════
# ŚLEDZENIE PEŁNEGO OBWODU: tor zasilania (+), tor masy, rozgałęzienia
# ═══════════════════════════════════════════════════════════════

# rodziny złączy do wyciągnięcia czytelnej nazwy typu z opisu BOM
_CONN_TYPE_RE = re.compile(
    r"(Junior\s+Power\s+Timer|Junior\s+Timer|Standard\s+Power\s+Timer"
    r"|Micro\s+Timer|Superseal\s*[\d.]*|MATE-?N-?LOK|MULTI-?INTERLOK"
    r"|MINI-?FIT\s*(?:JR\.?|3\.0)?|Micro-?Fit\s*3\.0|FASTIN-?FASTON\s*\d*"
    r"|FF\s*250|IEC\s*C\d+|PP\s*\d+/\d+|MCP|DEUTSCH\s*DT\w*|AMP|Molex)",
    re.IGNORECASE)
_CONN_TYPE_FILLER = re.compile(
    r"\b(unsealed|sealed|housing|receptacle|plug|connector|connectors"
    r"|commercial|series|female|male|wire-to-wire|rectangular|power"
    r"|crimp|terminal|positions?|pos\.?|pitch|dual|row|assembly|assy"
    r"|genuine|system|only|multi|interlok)\b", re.IGNORECASE)

_CIRCUIT_FUSE_RE = re.compile(r"^(FH?|U)\d", re.IGNORECASE)
# -FR to w danych E3 końcówka tulejkowa (wire-end ferrule), nie oprawka
# bezpiecznika — wszystkie wpisy BOM FR* w projektach to ferrule/fastony.
_FUSE_HOLDER_RE = re.compile(r"^FH\d", re.IGNORECASE)   # oprawka -FH
_FUSE_ELEM_RE = re.compile(r"^F\d", re.IGNORECASE)         # element topikowy -F
# Katalogowy limit obciążalności gniazda w opisie artykułu ('up to 30A') —
# mylący, bo to nie prąd osadzonego bezpiecznika (FH15: max 30A, F19 20A).
_HOLDER_MAX_RE = re.compile(
    r"\b(?:up\s*to|max\.?|maks\.?)\s+\d+(?:[.,]\d+)?\s*a\b", re.IGNORECASE)


def _strip_holder_rating_text(s):
    """Opis oprawki bez limitu katalogowego ('FUSE HOLDER ... UP TO 30A
    12/24VDC' -> '... AUTO FUSES 12/24VDC')."""
    if not s:
        return s
    return re.sub(r"\s{2,}", " ", _HOLDER_MAX_RE.sub("", s)).strip(" ·,-")


# Słowa kluczowe w funkcji/opisie złącza wskazujące, że jest to złącze
# modułu sterownika (Acetech, Carnation, EVPSS, Inomatic, CODE3 Switch Node, ...).
_CIRCUIT_CTRL_CONN_KEYWORDS = re.compile(
    r"\b(ACETECH|CARNATION|EVPSS|INOMATIC|OXP|CONTROLLER|STEROWNIK|ECU|MODULE|MODU[LŁ]"
    r"|CODE\s*3|SWITCH\s+NODE)\b",
    re.IGNORECASE)


def _connector_type_name(desc):
    """Krótka nazwa rodziny złącza z opisu BOM (np. 'Junior Timer',
    'Mini-Fit Jr.', 'Superseal 1.5', 'MATE-N-LOK')."""
    if not desc:
        return ""
    m = _CONN_TYPE_RE.search(desc)
    if m:
        name = re.sub(r"[\s_]+", " ", m.group(1)).strip(" .")
        return name[:40]
    raw = re.split(r"[;,]", desc)[0].strip()
    first = _CONN_TYPE_FILLER.sub("", raw)
    first = re.sub(r"\s{2,}", " ", first).strip(" ,.-:")
    # gdy po odjeciu okreslen ogolnych zostaje za malo, pokaz surowy poczatek
    if len(first) < 5:
        first = raw
    return first[:40]
_CIRCUIT_MODULE_RE = re.compile(r"^A\d", re.IGNORECASE)
_CIRCUIT_RELAY_RE = re.compile(r"^K\d", re.IGNORECASE)
_CIRCUIT_RT_RE = re.compile(r"^RT\d", re.IGNORECASE)
_CIRCUIT_PASS_RE = re.compile(r"^(X|SP|XS|FH?|F|U)\d", re.IGNORECASE)

_PL_FOLD = str.maketrans({
    "Ą": "A", "Ć": "C", "Ę": "E", "Ł": "L", "Ń": "N", "Ó": "O",
    "Ś": "S", "Ź": "Z", "Ż": "Z",
    "ą": "a", "ć": "c", "ę": "e", "ł": "l", "ń": "n", "ó": "o",
    "ś": "s", "ź": "z", "ż": "z",
})

_CIRCUIT_STOP_TOKENS = {
    "BRAK", "NIE", "DZIALA", "NAPIECIA", "NAPIECIE", "OBWOD", "OBWODU",
    "NR", "NO", "PIN", "PINU", "NA", "W", "DO", "Z", "ZA", "I", "ORAZ",
    "THE", "IS", "AND", "FOR", "AT", "OF", "TO", "DER", "DIE", "DAS",
}

# Synonimy pojęć w nazwach obwodów (PL <-> EN / skróty z raportów Zuken)
_CIRCUIT_GND_TOKENS = {"GND", "MASA", "MASSE", "EARTH", "GROUND"}

_CIRCUIT_SYNONYMS = {
    "GNIAZDO": {"SOCKET", "JACK", "SKT", "OUTLET"},
    "GNIAZDKO": {"SOCKET", "JACK", "SKT", "OUTLET"},
    "SOCKET": {"GNIAZDO", "JACK", "SKT", "OUTLET"},
    "JACK": {"SOCKET", "SKT", "GNIAZDO"},
    "SKT": {"SOCKET", "JACK", "GNIAZDO"},
    "MASA": {"GND", "GROUND", "EARTH"},
    "MASOWA": {"GND", "GROUND"},
    "GND": {"MASA", "GROUND", "EARTH"},
    "GROUND": {"GND", "MASA"},
    "SWIATLA": {"LIGHTS", "LIGHT", "LAMPS"},
    "SWIATLO": {"LIGHT", "LAMP"},
    "LAMPA": {"LAMP", "LIGHT"},
    "LAMPY": {"LAMPS", "LIGHTS"},
    "LIGHT": {"LAMP", "LAMPA", "SWIATLO"},
    "LIGHTS": {"SWIATLA", "LAMPY"},
    "ZASILANIE": {"POWER", "FEED", "SUPPLY"},
    "POWER": {"ZASILANIE", "FEED", "SUPPLY"},
    "FEED": {"ZASILANIE", "POWER"},
    "SYRENA": {"SIREN"}, "SIREN": {"SYRENA"},
    "INKUBATOR": {"INCUBATOR"}, "INCUBATOR": {"INKUBATOR"},
    "NOSZE": {"STRETCHER"}, "STRETCHER": {"NOSZE"},
    "WENTYLATOR": {"FAN", "BLOWER"}, "FAN": {"WENTYLATOR", "BLOWER"},
    "DRZWI": {"DOOR", "DOORS"}, "DOOR": {"DRZWI"}, "DOORS": {"DRZWI"},
    "KLIMATYZACJA": {"AC", "CLIMATE", "HVAC"},
    "HVAC": {"KLIMATYZACJA", "CLIMATE", "AC"},
    "OGRZEWANIE": {"HEATER", "HEAT"}, "HEATER": {"OGRZEWANIE", "HEAT"},
    "INTERKOM": {"INTERCOM"}, "INTERCOM": {"INTERKOM"},
    "POMPA": {"PUMP"}, "PUMP": {"POMPA"},
    "SILNIK": {"MOTOR"}, "MOTOR": {"SILNIK"},
    "AKUMULATOR": {"BATTERY"}, "BATTERY": {"AKUMULATOR"},
    "LADOWARKA": {"CHARGER"}, "CHARGER": {"LADOWARKA"},
    "TYLNE": {"REAR"}, "REAR": {"TYLNE"},
    "PRZEDNIE": {"FRONT"}, "FRONT": {"PRZEDNIE"},
    "NIEBIESKIE": {"BLUES", "BLUE"}, "BLUES": {"NIEBIESKIE", "BLUE"},
    "CZERWONE": {"REDS", "RED"}, "REDS": {"CZERWONE", "RED"},
    "ROBOCZE": {"SCENE", "WORK"}, "SCENE": {"ROBOCZE", "WORK"},
    "INWERTER": {"INVERTER"}, "INVERTER": {"INWERTER"},
    "PRZETWORNICA": {"INVERTER", "INWERTER"},
}


def _circuit_tokens(text):
    t = (text or "").translate(_PL_FOLD).upper()
    return [tk for tk in re.findall(r"[A-Z0-9]+(?:\.[0-9]+)?", t)
            if tk not in _CIRCUIT_STOP_TOKENS]


def _signal_node_map(cur, conn_proj_ids):
    """signal -> {(device, pin)} dla projektów połączeń."""
    out = {}
    if not conn_proj_ids:
        return out
    ph = ",".join("?" for _ in conn_proj_ids)
    for r in cur.execute(f"""
        SELECT signal, signal_name, from_device, from_pin, to_device, to_pin
        FROM zuken_connections
        WHERE project_id IN ({ph}) AND COALESCE(TRIM(signal), '') != '' ORDER BY id;
    """, conn_proj_ids):
        sig = (r["signal"] or "").strip()
        if not sig:
            continue
        a = ((r["from_device"] or "").strip(), (r["from_pin"] or "").strip())
        b = ((r["to_device"] or "").strip(), (r["to_pin"] or "").strip())
        # Indeksuj też nazwę funkcji sygnału (np. 'Motor 1') — zapytanie po nazwie
        # trafia na numer sieci (np. '315_1')
        for label in (sig, (r["signal_name"] or "").strip()):
            if not label:
                continue
            nodes = out.setdefault(label, set())
            if a[0]:
                nodes.add(a)
            if b[0]:
                nodes.add(b)
    return out


def _wire_number_nodes(cur, conn_proj_ids, wire_no):
    """Końce przewodu o dokładnym numerze ('66A') — {(device, pin)}."""
    wn = (wire_no or "").strip()
    if not conn_proj_ids or not wn or len(wn) > 24:
        return set()
    ph = ",".join("?" for _ in conn_proj_ids)
    out = set()
    for r in cur.execute(f"""
        SELECT from_device, from_pin, to_device, to_pin FROM zuken_connections
        WHERE project_id IN ({ph}) AND UPPER(TRIM(wire_number)) = UPPER(?) ORDER BY id;
    """, (*conn_proj_ids, wn)):
        for d, p in ((r["from_device"], r["from_pin"]), (r["to_device"], r["to_pin"])):
            if (d or "").strip():
                out.add(((d or "").strip(), (p or "").strip()))
    return out


def _match_signals(query, sig_nodes, limit=6, groups=None):
    """Dopasowuje zapytanie do nazw sygnałów: każda grupa tokenów zapytania
    musi pasować do tokenu sygnału (dokładnie albo przez synonim/alias).
    Sortowanie: najmniej nadmiarowych tokenów w sygnale."""
    if groups is None:
        q_toks = _circuit_tokens(query)
        if not q_toks:
            return []
        groups = [{tk} | _CIRCUIT_SYNONYMS.get(tk, set()) for tk in q_toks]
    allv = set().union(*groups)
    # degradacja wariantów masowych: sygnał z tokenem GND/MASA/… przy
    # zapytaniu bez słowa masy schodzi za trafienia nie-masowe — wariant
    # 'GND Siren Cancel' nie wypycha właściwego sygnału z góry listy
    # zapytanie dotyczy masy, gdy którakolwiek grupa składa się z samych
    # tokenów masowych (token 'gnd/masa' + ich synonimy tworzą taką grupę)
    q_gnd = any(g and g <= _CIRCUIT_GND_TOKENS for g in groups)
    scored = []
    for sig in sig_nodes:
        s_toks = set(_circuit_tokens(sig))
        if not s_toks:
            continue
        if all(g & s_toks for g in groups):
            gnd_pen = 1 if (s_toks & _CIRCUIT_GND_TOKENS) and not q_gnd else 0
            scored.append((gnd_pen, len(s_toks - allv), len(s_toks), sig))
    scored.sort()
    out = [s for _, _, _, s in scored[:limit]]
    loose = getattr(groups, "loose", None)
    if not out and loose:
        return _match_signals(query, sig_nodes, limit=limit, groups=loose)
    return out


def _tokens_match(a, b):
    """Dopasowanie tokenu opisu do tokenu sygnału: dokładne, synonim
    lub przedrostek (SOCKET~SOCKETS) przy min. 4 znakach."""
    if a == b:
        return True
    if b in _CIRCUIT_SYNONYMS.get(a, ()) or a in _CIRCUIT_SYNONYMS.get(b, ()):
        return True
    return len(a) >= 4 and len(b) >= 4 and (a.startswith(b) or b.startswith(a))


def _match_devices_by_function(query, dev_funcs, wired_cleans, limit=3,
                               dev_hay=None, groups=None):
    """Zapytanie opisowe ('gniazdo 7/12V', 'gniazdo NAK') -> urządzenia po
    nazwie funkcji BOM (X192 'Socket 7/12V DEFI'). Każda grupa tokenów
    zapytania musi trafić w token opisu urządzenia (dokładnie, synonim,
    alias firmowy, przedrostek). dev_hay: clean -> dodatkowy tekst
    (opis BOM + pełny kod urządzenia z lokalizacją, np. '=KKK+NAK-G4').
    Urządzenie spoza raportu połączeń (gniazdo z samymi konektorami w wiązce)
    mostkujemy do urządzeń w wiązce, których funkcja jest podzbiorem jego
    funkcji (X193 'Socket Defi +', X194 'Socket Defi -').
    Zwraca (hits [(clean, funkcja)], wired [clean])."""
    q_toks = _circuit_tokens(query)
    if not q_toks or all(t.isdigit() for t in q_toks):
        return [], []
    funcs = {}
    for k, f in (dev_funcs or {}).items():
        c = (clean_device_code(k) or k).upper()
        if f and c not in funcs:
            funcs[c] = f
    if dev_hay:
        for c, extra in dev_hay.items():
            extra = " ".join(extra) if isinstance(extra, (list, tuple)) else extra
            if not extra:
                continue
            funcs[c] = (funcs.get(c, "") + " " + extra).strip()
    ftoks = {c: set(_circuit_tokens(f)) for c, f in funcs.items()}
    grps = groups or [{tk} | _CIRCUIT_SYNONYMS.get(tk, set()) for tk in q_toks]
    scored = sorted((len(ft) - len(grps), _natural_sort_key(c), c)
                    for c, ft in ftoks.items()
                    if ft and all(any(_tokens_match(gt, t) for gt in g for t in ft)
                                  for g in grps))
    hits = [(c, funcs[c]) for _, _, c in scored[:limit]]
    wired = []
    for c, _f in hits:
        if c in wired_cleans:
            cands = [c]
        else:
            ft = ftoks[c]
            cands = sorted((d for d in wired_cleans
                            if len(ftoks.get(d, ())) >= 2
                            and all(any(_tokens_match(x, t) for t in ft) for x in ftoks[d])),
                           key=_natural_sort_key)
        for d in cands:
            if d not in wired:
                wired.append(d)
    return hits, wired


# Aliasy firmowe wbudowane: fraza robocza -> tokeny występujące w danych
# projektu (funkcje BOM, opisy, nazwy sygnałów, kody lokalizacji).
# 'NAK' = firmowe określenie gniazda zewnętrznego 115/230V (auto-eject);
# w projektach istnieje też kod lokalizacji +NAK (np. '=KKK+NAK-G4'),
# więc alias dopasowuje też tokeny kodów urządzeń.
# ';' w terminach dzieli alias na części — każda część to osobna,
# wymagana grupa alternatyw ('zapalniczka' -> SOCKET;12V = gniazda 12V,
# bo urządzenie musi trafić i w SOCKET i w 12V).
_ASSIST_BUILTIN_ALIASES = [
    ("NAK", "EJECT AUTO-EJECT SHORELINE DISCONNECT"),
    ("GNIAZDO NAK", "EJECT AUTO-EJECT SHORELINE DISCONNECT"),
    ("GNIAZDO ZEWNĘTRZNE", "EJECT AUTO-EJECT SHORELINE DISCONNECT"),
    ("GNIAZDO SIECIOWE", "EJECT AUTO-EJECT SHORELINE DISCONNECT"),
    ("ZAPALNICZKA", "SOCKET OUTLET; 12V"),
    ("GNIAZDO ZAPALNICZKOWE", "SOCKET OUTLET; 12V"),
]


def _alias_map(cur):
    """frozenset(tokenów frazy) -> [set(tokenów części), ...].
    Tokeny w obrębie części to alternatywy (OR); części rozdzielone ';'
    to osobne, wymagane grupy (AND). Aliasy z bazy (zuken_query_aliases)
    zlewane z wbudowanymi — fraza użytkownika o tym samym brzmieniu
    rozszerza wbudowaną."""
    m = {}

    def add(phrase, terms):
        pt = frozenset(_circuit_tokens(phrase))
        parts = [set(_circuit_tokens(p)) for p in str(terms or "").split(";")]
        parts = [p for p in parts if p]
        if pt and parts:
            m.setdefault(pt, []).extend(parts)

    for p, t in _ASSIST_BUILTIN_ALIASES:
        add(p, t)
    try:
        for r in cur.execute("SELECT phrase, terms FROM zuken_query_aliases"):
            add(r["phrase"], r["terms"])
    except Exception:
        pass
    return m


def _term_phrase_substitutions(q_toks, cur=None):
    """Pokrycie tokenów zapytania CAŁYMI frazami słownika tłumaczeń.
    Zwraca [(pokryte_tokeny_zapytania, tokeny_formy)] — zachłannie od
    najdłuższych fraz, bez nakładania. Zastępuje dawne rozszerzanie
    kliką tokenów, która mieszała wszystkie wyrazy frazy z jej
    tłumaczeniami bez pozycji (GND -> 265 tokenów) i zatruwała grupy."""
    qs = set(q_toks)
    if not qs:
        return []
    cands = []
    for form, e in (_terms_map(cur) or {}).items():
        if e.get("kind") == "jargon":
            continue
        ftoks = [t for t in dict.fromkeys(_circuit_tokens(form or "")) if t]
        if not ftoks:
            continue
        best = None
        for txt in (form, e.get("pl"), e.get("en"), e.get("de")):
            tt = {t for t in _circuit_tokens(txt or "") if t}
            if tt and tt <= qs and (best is None or len(tt) > len(best)):
                best = tt
        if best:
            alltxt = " ".join(x for x in (form, e.get("pl"), e.get("en"),
                                          e.get("de")) if x)
            all_toks = {t for t in _circuit_tokens(alltxt) if t}
            cands.append((len(best), best, ftoks, all_toks))
    cands.sort(key=lambda c: -c[0])
    out, claimed = [], set()
    for _n, cov, ftoks, all_toks in cands:
        if cov & claimed:
            continue
        claimed |= cov
        out.append((cov, ftoks, all_toks))
    return out


def _query_token_groups(query, cur=None):
    """Grupy tokenów zapytania do dopasowania:
    {token} ∪ synonimy ∪ tokeny aliasów frazowych. Alias jednosłowowy
    ('NAK') rozszerza swój token; alias wielowyrazowy ('gniazdo zewnętrzne')
    scala wszystkie swoje tokeny w jedną grupę — cały jego wynik liczy
    się jedną alternatywą (sygnał 'SHORELINE' spełnia całą frazę).
    Części aliasu po ';' dają osobne wymagane grupy."""
    q_toks = _circuit_tokens(query)
    if not q_toks:
        return []
    # podstawienie frazowe słownika: tokeny pokryte całą frazą-tłumaczeniem
    # ('kasowanie syreny' = pl dla 'Siren Cancel') zastępujemy tokenami
    # formy oryginalnej — precyzyjnie, zamiast kliki wszystkich tokenów
    if cur is not None:
        try:
            subs = _term_phrase_substitutions(q_toks, cur)
        except Exception:
            subs = []
        loose_units = []
        loose_leftover = []
        if subs:
            covered_ph = set()
            form_toks = []
            for cov, ftoks, all_toks in subs:
                covered_ph |= cov
                form_toks.extend(ftoks)
                loose_units.append(all_toks)
            loose_leftover = [t for t in q_toks if t not in covered_ph]
            q_toks = loose_leftover + form_toks
    covered = set()
    groups = []
    if cur is not None:
        for ptoks, parts in _alias_map(cur).items():
            if not all(any(_tokens_match(p, t) for t in q_toks) for p in ptoks):
                continue
            hits = {t for t in q_toks if any(_tokens_match(p, t) for p in ptoks)}
            if not hits:
                continue
            covered |= hits
            for part in parts:
                g = set(part)
                if len(ptoks) == 1:
                    # alias jednosłowowy: sam token + synonimy ('NAK' trafia
                    # też w 'NAK Kl.50' / kod '+NAK-X9')
                    g |= hits
                    for t in hits:
                        g |= _CIRCUIT_SYNONYMS.get(t, set())
                else:
                    # fraza wielowyrazowa: tylko wyraziste (nie-kategorialne)
                    # słowa frazy dołączają do każdej części — 'NAK' tak,
                    # ale 'GNIAZDO' w 'gniazdo zapalniczkowe' nie może
                    # przepuścić każdego gniazda przez grupę '12V'
                    g |= {t for t in hits if not _assist_category(t)}
                groups.append(g)
    for t in q_toks:
        if t not in covered:
            groups.append({t} | _CIRCUIT_SYNONYMS.get(t, set()))
    if loose_units:
        class _Groups(list):
            pass
        out = _Groups(groups)
        out.loose = [set(u) for u in loose_units] + [
            {t} | _CIRCUIT_SYNONYMS.get(t, set()) for t in loose_leftover]
        return out
    return groups


def list_query_aliases():
    """Lista aliasów asystenta: wbudowane + zdefiniowane przez użytkownika."""
    init_zuken_tables()
    conn = get_db()
    cur = conn.cursor()
    rows = [{"phrase": p, "terms": t, "builtin": True}
            for p, t in _ASSIST_BUILTIN_ALIASES]
    for r in cur.execute(
            "SELECT id, phrase, terms FROM zuken_query_aliases ORDER BY phrase COLLATE NOCASE"):
        rows.append({"id": r["id"], "phrase": r["phrase"],
                     "terms": r["terms"], "builtin": False})
    conn.close()
    return {"aliases": rows}


def upsert_query_alias(phrase, terms):
    init_zuken_tables()
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO zuken_query_aliases (phrase, terms) VALUES (?, ?)
        ON CONFLICT(phrase) DO UPDATE SET terms = excluded.terms;
    """, ((phrase or "").strip(), (terms or "").strip()))
    conn.commit()
    conn.close()
    return list_query_aliases()


def delete_query_alias(phrase):
    init_zuken_tables()
    conn = get_db()
    cur = conn.cursor()
    cur.execute("DELETE FROM zuken_query_aliases WHERE phrase = ? COLLATE NOCASE",
                ((phrase or "").strip(),))
    conn.commit()
    conn.close()
    return list_query_aliases()


def _bom_device_descriptions(cur, bom_ids, dev_clean):
    """Opis+kategoria pozycji BOM dla kodu urządzenia nieobecnego
    w raporcie połączeń (np. A313 -> 'ProCar Power USB-C/A ...')."""
    if not bom_ids or not dev_clean:
        return []
    ph = ",".join("?" for _ in bom_ids)
    out = []
    for r in cur.execute(f"""
        SELECT DISTINCT i.description, i.category
        FROM zuken_bom_devices d
        JOIN zuken_bom_items i ON i.id = d.bom_item_id
        WHERE i.project_id IN ({ph}) AND UPPER(d.device_clean) = ? ORDER BY 1, 2
    """, (*bom_ids, dev_clean.upper())):
        txt = " ".join(x for x in ((r["description"] or "").strip(),
                                   (r["category"] or "").strip()) if x)
        if txt:
            out.append(txt)
    return out


def _match_signals_by_desc(descs, sig_nodes, limit=6):
    """Dopasowanie sygnałów po tokenach opisu BOM (luźniejsze niż
    _match_signals): liczymy tokeny opisu pokryte przez sygnał.
    Wymagane min. 2 trafienia albo jeden rzadki (<=3 sygnały razem)."""
    toks = list(dict.fromkeys(
        t for d in descs for t in _circuit_tokens(d)
        if len(t) >= 3 and not t.isdigit()))
    if not toks:
        return []
    scored = []
    for sig in sig_nodes:
        s_toks = set(_circuit_tokens(sig))
        if not s_toks:
            continue
        hits = sum(1 for t in toks
                   if any(_tokens_match(t, st) for st in s_toks))
        cov = sum(1 for st in s_toks
                  if any(_tokens_match(t, st) for t in toks))
        if hits:
            scored.append((-(hits + cov / len(s_toks)), len(s_toks), sig))
    if not scored:
        return []
    scored.sort()
    best_key = scored[0][0]
    if best_key > -1.5:  # pojedyncze trafienie: tylko gdy rzadkie
        return [s for _, _, s in scored][:limit] if len(scored) <= 3 else []
    return [s for neg, _, s in scored if neg == best_key][:limit]


def _circuit_evpss_for_signal(signal, carn, signal_names=()):
    """Wyjście EVPSS, którego nazwa funkcji dopasowuje się do sygnału
    (kodu lub nazwy sygnału, np. 'Heater Perm Feed')."""
    outs = (carn or {}).get("relevant_outputs") or []
    if not outs:
        return None
    candidates = [signal] + list(signal_names or ())
    if not any(candidates):
        return outs[0] if len(outs) == 1 else None

    def _covers(toks_a, toks_b):
        return all((({tk} | _CIRCUIT_SYNONYMS.get(tk, set())) & toks_b)
                   for tk in toks_a)

    for sig in candidates:
        if not sig:
            continue
        sig_toks = set(_circuit_tokens(sig))
        if not sig_toks:
            continue
        for out in outs:
            f_toks = set(_circuit_tokens(out.get("function") or ""))
            if f_toks and _covers(f_toks, sig_toks):
                return out
        for out in outs:
            f_toks = set(_circuit_tokens(out.get("function") or ""))
            if f_toks and _covers(sig_toks, f_toks):
                return out
    return outs[0] if len(outs) == 1 else None


def _dev_sl(d):
    """(system, lokalizacja-baza) z kodu '=SYS+LOK-DEV' — 'DPL4' i 'DPL'
    traktujemy jak jedno miejsce."""
    m = re.match(r"^=([^+]+)\+([^-]*)-", d or "")
    if not m:
        return ("", "")
    return (m.group(1), re.sub(r"\d+$", "", m.group(2)))


def _relay_geometry_map(cur, adj, ps_code, dev_funcs, bom_names):
    """Styczniki mocy nieobecne w raporcie połączeń (WM V231: zaciski
    śrubowe na stykach 5/5b + osobne złącze cewki) parowane wg pozycji
    etykiet na arkuszach PDF — na stronie schematu etykiety zacisków
    (-RT) i złącza cewki (-X) leżą tuż przy symbolu przekaźnika (-K).
    Zwraca {k_clean: {"device", "studs": [rt_dev_a, rt_dev_b],
                      "pins": ("5","5b"), "coil_dev", "coil_pins"}}."""
    out = {}
    if not adj or not ps_code:
        return out
    try:
        rows = cur.execute("""
            SELECT device_code, device_clean, function FROM zuken_ps_relays
            WHERE ps_code = ? AND (contacts_json IS NULL OR contacts_json IN ('', '[]')) ORDER BY id;
        """, (ps_code,)).fetchall()
    except Exception:
        rows = []
    clean2devs = {}
    pins_of = {}
    for (d, _p) in adj.keys():
        clean2devs.setdefault(clean_device_code(d) or d, set()).add(d)
        pins_of.setdefault(d, set()).add(_p)
    relays = {}
    for r in rows:
        dc = (r["device_clean"] or clean_device_code(r["device_code"]) or "").strip()
        if re.match(r"^K\d", dc) and dc not in clean2devs:
            relays[dc] = dict(r)
    if not relays:
        return out

    # główny schemat E3 projektu — _ps_fuse_schematic_row (największy
    # PDF bywa podręcznikiem, nie schematem: u Walii brał Mercedes BEG)
    try:
        schem = _ps_fuse_schematic_row(cur, ps_code)
    except Exception:
        schem = None
    if not schem or not schem["filepath"]:
        return out
    spath = resolve_kb_filepath(schem["filepath"], heal_db=True)
    if not spath or not os.path.exists(spath):
        return out
    sid, smtime = schem["id"], schem["file_mtime"]

    k_pages = {}
    for r in cur.execute("""
            SELECT symbol_clean, page_number FROM zuken_pdf_symbols
            WHERE schematic_id = ? AND symbol_type = 'relay' ORDER BY id;""", (sid,)):
        kc = (r["symbol_clean"] or "").strip()
        if kc in relays:
            k_pages.setdefault(kc, set()).add(r["page_number"])
    if not k_pages:
        return out

    k_lab_re = re.compile(r"-K\d+[A-Z]*")
    rt_lab_re = re.compile(r"-RT\d+")
    x_lab_re = re.compile(r"-X\d+[A-Za-z]*")
    RADIUS2 = 240 * 240
    votes = {}
    for kc, pgs in k_pages.items():
        for pg in pgs:
            items = _pdf_page_label_positions(sid, spath, pg, smtime)
            k_labs = [(x, y, l) for x, y, l in items if k_lab_re.fullmatch(l)]
            for kx, ky, klab in k_labs:
                if klab != "-" + kc:
                    continue
                others = [(x, y) for x, y, l in k_labs if l != klab]
                near_rt, near_x = [], []
                for x, y, l in items:
                    d2 = (x - kx) ** 2 + (y - ky) ** 2
                    if d2 >= RADIUS2:
                        continue
                    # etykieta bliżej innego przekaźnika -> nie nasza
                    if any((x - ox) ** 2 + (y - oy) ** 2 <= d2 for ox, oy in others):
                        continue
                    if rt_lab_re.fullmatch(l):
                        near_rt.append((d2, x, y, l))
                    elif x_lab_re.fullmatch(l):
                        near_x.append((d2, x, y, l))
                # zacisk na śrubie stycznika ma tylko jeden przewód —
                # listwy/rozdzielacze odrzucamy od razu
                near_rt = [t for t in near_rt
                           if any(sum(len(adj.get((d, p), {})) for p in pins_of.get(d, ())) == 1
                                  for d in (clean2devs.get(t[3][1:]) or ()))]
                near_rt.sort()
                near_x.sort()
                studs = near_rt[:2]
                if len(studs) == 2:
                    # wyższa etykieta na arkuszu = styk 5, niższa = 5b
                    studs.sort(key=lambda t: -t[2])
                    key = ((studs[0][3][1:], studs[1][3][1:]),
                           near_x[0][3][1:] if near_x else "")
                    votes.setdefault(kc, {})
                    votes[kc][key] = votes[kc].get(key, 0) + 1

    # urządzenia z co najmniej jednym prawdziwym przewodem (nie tylko
    # wierszami przynależności do sieci) — do wyboru wariantów -X185
    wired_devs = set()
    for (d, p), nbrs in adj.items():
        if d in wired_devs:
            continue
        for r in nbrs.values():
            if isinstance(r, dict) and r.get("_internal"):
                continue
            if any((r[k] or "").strip() for k in
                   ("signal", "signal_name", "wire_number",
                    "wire_color", "cross_section", "length")):
                wired_devs.add(d)
                break

    def _pick_dev(clean, prefer_func="", near_dev=""):
        """Nazwa etykiety -> kod urządzenia z raportu połączeń."""
        cands = sorted(clean2devs.get(clean) or ())
        if not cands:
            return ""
        pool = [d for d in cands if d in wired_devs] or cands
        if prefer_func:
            fu = prefer_func.upper()
            for d in pool:
                df = (dev_funcs.get(d) or dev_funcs.get(clean)
                      or bom_names.get(clean) or "").upper()
                if df and (df in fu or fu in df or
                           fu.split("(")[0].strip()[:8] in df):
                    return d
        if near_dev and len(pool) > 1:
            # numer złącza bywa powtórzony w kilku miejscach (-X187 to i
            # cewka przekaźnika, i mikrofon interkomu) — wygrywa ten sam
            # system/zbliżona lokalizacja co urządzenie obok etykiety
            ns, nl = _dev_sl(near_dev)
            def _aff(d):
                ds, dl = _dev_sl(d)
                return ((4 if ds and ds == ns else 0)
                        + (3 if dl and dl == nl else 0)
                        + (1 if nl and (dl.startswith(nl)
                                        or nl.startswith(dl)) else 0))
            return max(pool, key=_aff)
        return pool[0]

    for kc, cand in votes.items():
        (rt_hi, rt_lo), x_name = max(cand.items(), key=lambda kv: kv[1])[0]

        rfunc = relays[kc]["function"] or ""
        stud_devs = [_pick_dev(rt_hi, near_dev=relays[kc]["device_code"]),
                     _pick_dev(rt_lo, near_dev=relays[kc]["device_code"])]
        if not all(stud_devs):
            continue
        coil_dev = _pick_dev(x_name, prefer_func=rfunc,
                             near_dev=relays[kc]["device_code"]) if x_name else ""
        coil_pins = sorted({p for (dd, p) in adj if dd == coil_dev},
                           key=_natural_sort_key)[:2] if coil_dev else []
        out[kc] = {
            "device": relays[kc]["device_code"],
            "function": rfunc,
            "studs": stud_devs,
            "pins": ("5", "5b"),
            "coil_dev": coil_dev,
            "coil_pins": coil_pins,
        }
    return out


def _circuit_extend_adjacency(cur, adj, ps_code, dev_funcs=None, bom_names=None):
    """Dokłada wirtualne krawędzie wewnętrzne do grafu pinów:
    - bezpieczniki (FH/F): element topikowy zwiera piny oprawki,
    - przekaźniki: styk zasilania 30 do styków roboczych 87/87A
      (wg contacts_json; cewka 85/86 pozostaje osobnym obwodem),
    - styczniki mocy spoza raportu (WM V231): para zacisków śrubowych
      5/5b wg geometrii etykiet PDF, cewka przez złącze (-X185 itd.),
    - gniazda przekaźników bez mapowania pinów: para styków wnioskowana
      z sygnałów (ta sama sieć / para IN-OUT / piny 2-8 gniazda 9-pin).
    Zwraca (adj, internal_devs, relay_coils). internal_devs to urządzenia
    przechodnie; relay_coils[dev] = {clean, function, coil_label,
    coil_nodes: [(dev, pin), ...]} — piny obwodu cewki do diagnozy."""
    internal_devs = set()
    relay_coils = {}
    if not adj:
        return adj, internal_devs, relay_coils

    dev_pins = {}
    for (d, p) in adj.keys():
        dev_pins.setdefault(d, set()).add(p)

    def _mark(kind, label, relay_dev=""):
        return {"signal": "", "signal_name": "", "wire_number": "", "wire_color": "",
                "cross_section": "", "wire_type": "", "length": "",
                "_internal": kind, "_internal_label": label,
                "_relay_dev": relay_dev}

    def _link(dev, pa, pb, kind, label, relay_dev="", pin_names=None):
        a, b = (dev, pa), (dev, pb)
        if pa == pb or a not in adj or b not in adj or b in adj.get(a, {}):
            return
        row = _mark(kind, label, relay_dev)
        if pin_names:
            row["_pin_names"] = pin_names
        adj.setdefault(a, {})[b] = row
        adj.setdefault(b, {})[a] = row
        internal_devs.add(dev)

    def _link_nodes(na, nb, kind, label, relay_dev="", pin_names=None):
        if na == nb or na not in adj or nb in adj.get(na, {}):
            return
        row = _mark(kind, label, relay_dev)
        if pin_names:
            row["_pin_names"] = pin_names
        adj.setdefault(na, {})[nb] = row
        adj.setdefault(nb, {})[na] = row

    for dev, pins in dev_pins.items():
        c = clean_device_code(dev) or ""
        if _CIRCUIT_FUSE_RE.match(c) and len(pins) >= 2:
            ps = sorted(pins, key=_natural_sort_key)
            for i in range(len(ps)):
                for j in range(i + 1, len(ps)):
                    _link(dev, ps[i], ps[j], "fuse", c)
                    _fr = adj.get((dev, ps[i]), {}).get((dev, ps[j]))
                    if isinstance(_fr, dict):
                        _fr["_fuse_dev"] = dev

    try:
        if ps_code:
            rows = cur.execute(
                "SELECT device_code, device_clean, function, article_number,"
                " contacts_json, socket_code FROM zuken_ps_relays"
                " WHERE ps_code = ? ORDER BY id",
                (ps_code,)).fetchall()
        else:
            rows = cur.execute(
                "SELECT device_code, device_clean, function, article_number,"
                " contacts_json, socket_code"
                " FROM zuken_ps_relays ORDER BY id").fetchall()
    except Exception:
        rows = []
    clean2dev = {}
    for d in dev_pins:
        clean2dev.setdefault(clean_device_code(d) or d, d)
    for r in rows:
        try:
            contacts = json.loads(r["contacts_json"] or "[]")
        except Exception:
            continue
        dev = r["device_code"]
        if dev not in dev_pins:
            dev = clean2dev.get(clean_device_code(dev) or "", dev)
        # wkład -K spoza raportu: styki/cewka żyją na okablowanym
        # gnieździe (socket_code → np. X318 dla K4) — węzły krawędzi
        # i cewki muszą wskazywać gniazdo, atrybucja zostaje przy -K
        if dev not in dev_pins:
            _sock_dev = clean2dev.get(
                clean_device_code(r["socket_code"] or "") or "", "")
            if _sock_dev:
                dev = _sock_dev
        rp_map = {}
        for ct in contacts:
            rp = str(ct.get("relay_pin") or "").strip().upper()
            cp = str(ct.get("pin") or "").strip()
            if rp and cp:
                rp_map.setdefault(rp, set()).add(cp)
        label = (r["device_clean"] or clean_device_code(r["device_code"])
                 or clean_device_code(dev) or dev)
        coil = sorted({str(ct.get("pin") or "").strip() for ct in contacts
                       if "Cewka" in (ct.get("role") or "")},
                      key=_natural_sort_key)
        if coil:
            relay_coils[r["device_code"]] = {
                                "clean": label, "function": "",
                                "coil_label": clean_device_code(dev) or dev,
                                "coil_nodes": [(dev, p) for p in coil],
                                "coil_names": {
                                    str(ct.get("pin") or "").strip():
                                        str(ct.get("relay_pin") or "").strip()
                                    for ct in contacts
                                    if "Cewka" in (ct.get("role") or "")
                                    and str(ct.get("relay_pin") or "").strip()}}
        for p30 in rp_map.get("30", ()):
            for tgt in ("87", "87A"):
                tname = "87a" if tgt == "87A" else tgt
                for p87 in rp_map.get(tgt, ()):
                    _link(dev, p30, p87, "relay", f"{label} 30\u2192{tname}",
                          relay_dev=r["device_code"],
                          pin_names={f"{dev}|{p30}": "30",
                                     f"{dev}|{p87}": tname})
        # styczniki bez numeracji 30/87 (np. K2 zasilania inwertera):
        # dokladnie 2 styki robocze bez relay_pin = para styku glownego.
        # Tylko aparaty K* — zlacza X* (np. X187: FASTIN 2-pos) nie zwieraja
        # pinow wewnetrznie; para laczona jest dopiero przez wtyk odbiornika.
        _dc_clean = (r["device_clean"] or clean_device_code(dev) or "")
        work = sorted({str(ct.get("pin") or "").strip() for ct in contacts
                       if str(ct.get("pin") or "").strip()
                       and not str(ct.get("relay_pin") or "").strip()
                       and "Styk roboczy" in (ct.get("role") or "")}
                      ) if re.match(r"^K\d", _dc_clean) else []
        if len(work) == 2:
            _link(dev, work[0], work[1], "relay", f"{label} styk",
                  relay_dev=r["device_code"],
                  pin_names={f"{dev}|{work[0]}": work[0],
                             f"{dev}|{work[1]}": work[1]})

    # ── gniazda przekaźników bez mapowania pinów (Walia 8JA 003 526-002):
    # styki wnioskowane z sygnałów — para na tej samej sieci, para
    # 'nazwa IN'/'nazwa OUT' albo piny 2-8; pin z przewodem GND to cewka.
    k_relays = {}   # clean K -> (device_code, function) — do etykiet styków
    for r in rows:
        dc = (r["device_clean"] or clean_device_code(r["device_code"]) or "")
        if re.match(r"^K\d", dc):
            k_relays[dc] = (r["device_code"], (r["function"] or "").strip())
    for r in rows:
        try:
            contacts = json.loads(r["contacts_json"] or "[]")
        except Exception:
            continue
        if not contacts or any(str(ct.get("relay_pin") or "").strip()
                               for ct in contacts):
            continue
        dev = r["device_code"]
        if dev not in dev_pins:
            dev = clean2dev.get(clean_device_code(dev) or "", "")
        if not dev:
            continue
        d_clean = clean_device_code(dev) or dev
        pin_sig = {}
        for ct in contacts:
            pin = str(ct.get("pin") or "").strip()
            if pin:
                pin_sig[pin] = ((ct.get("signal_name") or "").strip()
                                or (ct.get("signal") or "").strip())
        if len(pin_sig) < 4:
            continue
        gnd_pins = {p for p, s in pin_sig.items()
                    if "GND" in s.upper() or "MAS" in s.upper()}
        work_pins = sorted(set(pin_sig) - gnd_pins)
        pair = None
        by_sig = {}
        for p in work_pins:
            if pin_sig[p]:
                by_sig.setdefault(pin_sig[p].upper(), []).append(p)
        for _s, ps in by_sig.items():
            if len(ps) == 2:
                pair = sorted(ps, key=_natural_sort_key)
                break
        if pair is None and "8JA 003 526" in (r["article_number"] or ""):
            if "2" in work_pins and "8" in work_pins:
                pair = ["2", "8"]
        if pair is None:
            best_cp, best_len = None, 3
            for i in range(len(work_pins)):
                for j in range(i + 1, len(work_pins)):
                    wa = re.findall(r"[A-Z]{2,}", pin_sig[work_pins[i]].upper())
                    wb = set(re.findall(r"[A-Z]{2,}", pin_sig[work_pins[j]].upper()))
                    common = [w for w in wa if w in wb and len(w) >= 4]
                    if common and max(len(w) for w in common) > best_len:
                        best_len = max(len(w) for w in common)
                        best_cp = [work_pins[i], work_pins[j]]
            pair = best_cp
        if pair:
            # przekaźnik w gnieździe: ta sama funkcja w BOM (X318 'Horning'
            # -> K4 'Horning')
            sfunc = ((dev_funcs or {}).get(dev) or (dev_funcs or {}).get(d_clean)
                     or r["function"] or "").upper()
            rl_dev, rl_clean = dev, d_clean
            for kc, (kd, kf) in k_relays.items():
                kfu = (kf or "").upper()
                if kfu and (kfu in sfunc or sfunc in kfu or
                            kfu.split()[0] == (sfunc.split() or [""])[0]):
                    rl_dev, rl_clean = kd, kc
                    break
            _link(dev, pair[0], pair[1], "relay",
                  f"{rl_clean} styk ({d_clean})" if rl_dev != dev
                  else f"{d_clean} styk",
                  relay_dev=rl_dev,
                  pin_names={f"{dev}|{pair[0]}": pair[0],
                             f"{dev}|{pair[1]}": pair[1]})
            coil_left = sorted(set(pin_sig) - set(pair), key=_natural_sort_key)
            relay_coils.setdefault(rl_dev, {
                "clean": rl_clean, "function": "",
                "coil_label": f"{d_clean}",
                "coil_nodes": [(dev, p) for p in coil_left]})

    # ── styczniki mocy spoza raportu połączeń (WM V231): styki 5/5b to
    # śrubki z końcówkami oczkowymi — para wg geometrii etykiet PDF.
    for kc, info in _relay_geometry_map(cur, adj, ps_code,
                                        dev_funcs or {}, bom_names or {}).items():
        studs = info["studs"]
        pa, pb = info["pins"]
        for pina in sorted(dev_pins.get(studs[0], ()), key=_natural_sort_key):
            for pinb in sorted(dev_pins.get(studs[1], ()), key=_natural_sort_key):
                _link_nodes((studs[0], pina), (studs[1], pinb), "relay",
                            f"{kc} {pa}\u2194{pb}", relay_dev=info["device"],
                            pin_names={f"{studs[0]}|{pina}": pa,
                                       f"{studs[1]}|{pinb}": pb})
        relay_coils.setdefault(info["device"], {
            "clean": kc, "function": info["function"],
            "coil_label": (clean_device_code(info["coil_dev"]) or info["coil_dev"]),
            "coil_nodes": [(info["coil_dev"], p) for p in info["coil_pins"]]
                          if info["coil_dev"] else []})

    # ── pary wtyk-gniazdo (X300 <-> X300'): eksport nie zawsze zawiera wiersz
    # łączący połówki złącza — doklejamy syntetyczną krawędź 'mate' między
    # tymi samymi pinami, żeby tor przechodził przez złącze aż do odbiornika,
    # a nie kończył się na obudowie. Gdzie wiersz mate istnieje, _link_nodes
    # odpada (krawędź już jest).
    by_clean = {}
    for dev in dev_pins:
        c = clean_device_code(dev) or dev
        if re.match(r"X\d", c):
            by_clean.setdefault(c, []).append(dev)
    for c, dlist in by_clean.items():
        if len(dlist) < 2:
            continue
        # numery -X powtarzają się na obcych złączach projektu (X187: wtyk
        # cewki K7, mikrofon interkomu, gniazda w innych wiązkach) — para
        # wtyk-gniazdo istnieje tylko między wersją z primem (-X187') a
        # bazową; bez primu łączymy tylko jednoznaczną parę dwóch
        primed = [d for d in dlist if "'" in d]
        plain = [d for d in dlist if "'" not in d]
        pairs = []
        if primed:
            for dp in primed:
                _ps, _pl = _dev_sl(dp)
                def _aff2(u, _ps=_ps, _pl=_pl):
                    _us, _ul = _dev_sl(u)
                    return ((_us == _ps) + (_ul == _pl) * 2
                            + bool(_ul and _pl and (_ul.startswith(_pl)
                                                    or _pl.startswith(_ul))))
                _best = max(plain, key=_aff2) if plain else None
                if _best is not None and (_aff2(_best) or len(plain) == 1):
                    pairs.append((dp, _best))
        elif len(dlist) == 2:
            pairs = [tuple(dlist)]
        for da, db in pairs:
            for p in dev_pins[da] & dev_pins[db]:
                _link_nodes((da, p), (db, p), "mate", f"{c} \u21c4")

    # ── szyny zbiorcze skrzynek Mega/MIDI: raport okablowuje tylko
    # jednopinowe uchwyty -U; elementy topikowe -F i listwę zbiorczą
    # dokładamy jako krawędzie syntetyczne (slot -U <-> element -F <->
    # węzeł szyny), bo bez nich sieć zasilania z akumulatora jest
    # rozłączona. Krawędź element<->szyna niesie meta _rail_* —
    # trace_circuit pozwala torowi wyjść z szyny tylko przez element
    # zasilający (feed), żeby gałęzie sąsiednich bezpieczników nie
    # mieszały się do obwodu.
    try:
        _rci, _rbm = _ps_project_ids(cur, ps_code)
        _rails = _ps_fuse_rails(cur, _rci, ps_code, adj)
    except Exception:
        _rails = {"slots": {}, "groups": []}
    _usplit = _rails.get("u_split") or {}
    for _ud, _usp in _usplit.items():
        # rozbicie scalonego pinu '' slotu na kołki '1'/'2' — przenosimy
        # raportowe krawędzie terminali na właściwy kołek
        _old = (_ud, "")
        for _pn in ("1", "2"):
            _nn = (_ud, _pn)
            adj.setdefault(_nn, {})
            for _rt in _usp["pins"].get(_pn) or ():
                _src = (_rt, "1")
                _row = adj.get(_old, {}).get(_src)
                if _row is None:
                    continue
                adj.setdefault(_nn, {})[_src] = _row
                adj.setdefault(_src, {})[_nn] = _row
                del adj[_old][_src]
                del adj[_src][_old]
        if _old in adj and not adj[_old]:
            del adj[_old]
    for gi, g in enumerate(_rails["groups"], 1):
        members = [m for m in g["members"]
                   if (m["slot"], "") in adj
                   or (m["slot"], "1") in adj
                   or (m["slot"], "2") in adj]
        if len(members) < 2:
            continue
        rail_dev = (members[0]["slot"].rsplit("-", 1)[0]
                    + f"-SZYNA{gi}")
        rail_node = (rail_dev, "")
        adj.setdefault(rail_node, {})
        internal_devs.add(rail_dev)
        for m in members:
            slot_node = (m["slot"], "")
            elem_node = (m["elem"], "")
            adj.setdefault(elem_node, {})
            label = m["clean"] + (f" {m['rating']}" if m["rating"] else "")
            _usp = _usplit.get(m["slot"])
            if _usp:
                # kołek strony szyny na szynę; element między kołkami
                _feed = (m["slot"], _usp["rail_pin"])
                _out = (m["slot"],
                        "2" if _usp["rail_pin"] == "1" else "1")
                internal_devs.add(m["slot"])
                _link_nodes(rail_node, _feed, "busbar", label)
                _link_nodes(_feed, elem_node, "fuse", label)
                _link_nodes(elem_node, _out, "fuse", label)
                # meta _rail_* jak w modelu elem<->szyna — trace_circuit
                # wpuszcza na szynę tylko fizyczne odczepy i element
                # zasilający, bez wchodzenia w obwody sąsiednich -F
                for _na, _nb in ((rail_node, _feed), (_feed, elem_node),
                                 (elem_node, _out)):
                    _rr = adj.get(_na, {}).get(_nb)
                    if isinstance(_rr, dict) and "_rail_rail" not in _rr:
                        _rr["_rail_rail"] = rail_dev
                        _rr["_rail_elem"] = m["elem"]
                        _rr["_rail_feed"] = g["feed"] or ""
                    if (isinstance(_rr, dict) and "_fuse_dev" not in _rr
                            and (elem_node in (_na, _nb))):
                        _rr["_fuse_dev"] = m["elem"]
                internal_devs.add(m["elem"])
                continue
            _link_nodes(slot_node, elem_node, "fuse", label)
            _se = adj.get(slot_node, {}).get(elem_node)
            if isinstance(_se, dict):
                _se["_fuse_dev"] = m["elem"]
            if rail_node not in adj.get(elem_node, {}):
                rrow = _mark("fuse", label)
                rrow["_rail_rail"] = rail_dev
                rrow["_rail_elem"] = m["elem"]
                rrow["_rail_feed"] = g["feed"] or ""
                adj[elem_node][rail_node] = rrow
                adj[rail_node][elem_node] = rrow
            internal_devs.add(m["elem"])

    # bezpiecznik w oprawce/slocie nieobecnym w raporcie (np. F21 250A MEGA
    # w =BOX+BF-U120: RT53 nad, RT48 pod) — raport go nie zna, ale tor
    # prądu przechodzi przez element: dwa terminale z geometrii łączymy
    # krawędzią 'fuse'. Bezpieczniki na szynach-zworach ('bars') też
    # dostają krawędź — model ZW materializuje się tylko przy zapytaniu
    # o ten bezpiecznik, a tor przechodzący (X378: A2 -> F10 -> +COMMS)
    # potrzebuje ogniwa RT19 -> [F10] -> RT134 w grafie
    _fbars = _rails.get("bars") or {}
    for _fc, _tl in (_rails.get("terms") or {}).items():
        if len(_tl) != 2 or _tl[0] == _tl[1]:
            continue
        _fa = [nd for nd in adj if nd[0] == _tl[0]]
        _fb = [nd for nd in adj if nd[0] == _tl[1]]
        if len(_fa) == 1 and len(_fb) == 1:
            _link_nodes(_fa[0], _fb[0], "fuse", _fc)
            _te = adj.get(_fa[0], {}).get(_fb[0])
            if isinstance(_te, dict):
                _te["_fuse_clean"] = _fc
                _te["_fuse_dev"] = clean2dev.get(_fc) or ""

    # ── szyny zbiorcze wykryte wektorowo na schemacie ('bars'): miedziana
    # listwa łącząca odczepy -RT i strony szynowe elementów -F istnieje
    # fizycznie zawsze, nie tylko przy zapytaniu o bezpiecznik-członek —
    # bez tej krawędzi tor z odczepu (np. RT128 za F22) nie może dotrzeć
    # przez szynę do zasilania (RT8 → bateria) i tracer schodzi w obce
    # gałęzie (ładowarka przez F3). Węzeł ZW jako hub z krawędziami
    # 'busbar' do wszystkich odczepów; elementy -F są już w grafie
    # krawędziami 'fuse' terminal↔terminal (ich strona szynowa pokrywa
    # się z odczepem). Meta _rail_rail pozwala trace przycinać obce
    # obwody po wejściu na szynę. Węzeł trafia do internal_devs jak
    # węzły SZYNA banków -U — przelotowość w BFS nie zabrania
    # rysowania prostokąta szyny na diagramie.
    _zw_nodes = {}
    for _fc, _bmap in (_rails.get("bars") or {}).items():
        for _term, _bi in (_bmap or {}).items():
            _zw = (_bi.get("node") or "").strip()
            if not _zw:
                continue
            if _zw not in _zw_nodes:
                _zw_nodes[_zw] = {"label": _bi.get("label") or "",
                                  "holder": _bi.get("holder") or "",
                                  "taps": [], "patch_id": _bi.get("patch_id") or 0}
            for _bt in (_bi.get("taps") or ()):
                if _bt not in _zw_nodes[_zw]["taps"]:
                    _zw_nodes[_zw]["taps"].append(_bt)
            if not _zw_nodes[_zw]["holder"] and (_bi.get("holder") or ""):
                _zw_nodes[_zw]["holder"] = _bi["holder"]
    for _zw, _zi in _zw_nodes.items():
        if len(_zi["taps"]) < 2:
            continue
        _znode = (_zw, "")
        adj.setdefault(_znode, {})
        internal_devs.add(_zw)
        _zlbl = _zi["label"] or clean_device_code(_zw) or _zw
        for _tap in _zi["taps"]:
            for _nd in [nd for nd in list(adj.keys())
                        if nd[0] == _tap and nd != _znode]:
                _link_nodes(_znode, _nd, "busbar", _zlbl)
                _re = adj.get(_znode, {}).get(_nd)
                if isinstance(_re, dict):
                    if "_rail_rail" not in _re:
                        _re["_rail_rail"] = _zw
                        _re["_rail_elem"] = ""
                        _re["_rail_feed"] = ""
                    if _zi["holder"]:
                        _re["_bar_holder"] = _zi["holder"]
                    if _zi["patch_id"]:
                        _re["patch_id"] = _zi["patch_id"]

    # rozszczepiony slot spoza banku (samotny -U jak F17→=BOX+BF-U2
    # na PS011871): brak krawędzi elementu między kołkami — oba kołki
    # są ślepymi końcami i śledzenie nie dochodzi do baterii za
    # bezpiecznikiem. Domykamy kołki syntetyczną krawędzią 'fuse'.
    _slot_fc = {}
    for _fc, _sl in (_rails.get("slots") or {}).items():
        for _sd in _sl:
            _slot_fc.setdefault(_sd, _fc)
    for _ud, _usp in _usplit.items():
        _n1, _n2 = (_ud, "1"), (_ud, "2")
        if _n1 not in adj or _n2 not in adj or _n2 in adj.get(_n1, {}):
            continue
        if any(isinstance(r, dict)
               and r.get("_internal") in ("fuse", "busbar")
               for _pn in (_n1, _n2) for r in adj.get(_pn, {}).values()):
            continue
        _link_nodes(_n1, _n2, "fuse",
                    _slot_fc.get(_ud) or _ud.rsplit("-", 1)[-1])
        _ue = adj.get(_n1, {}).get(_n2)
        if isinstance(_ue, dict):
            _ue["_fuse_clean"] = _slot_fc.get(_ud) or ""
            _ue["_fuse_dev"] = clean2dev.get(_ue["_fuse_clean"]) or ""
        internal_devs.add(_ud)

    # ── bieguny akumulatorów: oczka -RT na szpilkach +/- nie mają
    # w raporcie kodu urządzenia (wiszące końcówki) — krawędź do węzła
    # (bateria, '+'/'−') odtwarzana z geometrii symbolu na schemacie
    try:
        _bats = _ps_battery_studs(cur, _rci, ps_code, adj)
        _dstud = _ps_device_studs(cur, _rci, ps_code, adj)
    except Exception:
        _bats, _dstud = {}, {}
    try:
        _blocks = _ps_block_devices(cur, _ps_project_ids(cur, ps_code)[1])
        _bstud = (_ps_block_studs(cur, _ps_project_ids(cur, ps_code)[0],
                                  ps_code, adj) if _blocks else {})
    except Exception:
        _blocks, _bstud = {}, {}
    _dstud = dict(_dstud or {})
    for _rtd, _bv in _bstud.items():
        _dstud.setdefault(_rtd, _bv)
    for _rtd, (_sdev, _spin, _slbl) in (_dstud or {}).items():
        if _rtd in (_bats or {}):
            continue
        _snode = (_sdev, _spin)
        adj.setdefault(_snode, {})
        for _nd in [nd for nd in list(adj.keys()) if nd[0] == _rtd]:
            _link_nodes(_nd, _snode, "stud", _slbl or _sdev)
    # nazwa akumulatora jak na panelu Carnation (AUX / COMMS / CHASSIS) —
    # z nazw sygnałów przewodów przy oczkach -RT jego biegunów
    # ('BATTERY FUSE AUX', 'COMMS GND', 'CHASS MAIN FEED')
    _bnames = {}
    for _rtd, (_bdev, _bpol, _blbl) in (_bats or {}).items():
        for _nd in [nd for nd in list(adj.keys()) if nd[0] == _rtd]:
            for _r in adj.get(_nd, {}).values():
                _sn = ((_r.get("signal_name") if isinstance(_r, dict)
                        else (_r["signal_name"] if _r else "")) or "").upper()
                for _m in re.findall(r"(AUX|COMMS?|CHASS|LIFT)", _sn):
                    _k = {"COMM": "COMMS", "CHASS": "CHASSIS"}.get(_m, _m)
                    _bnames.setdefault(_bdev, {}).setdefault(_k, 0)
                    _bnames[_bdev][_k] += 1
    _bnames = {d: max(c.items(), key=lambda kv: kv[1])[0]
               for d, c in _bnames.items()}
    for _rtd, (_bdev, _bpol, _blbl) in (_bats or {}).items():
        _bnode = (_bdev, _bpol)
        adj.setdefault(_bnode, {})
        for _nd in [nd for nd in list(adj.keys()) if nd[0] == _rtd]:
            if _bnode not in adj.get(_nd, {}):
                _link_nodes(_nd, _bnode, "battery", _blbl or _bdev)
                _br = adj.get(_nd, {}).get(_bnode)
                if isinstance(_br, dict):
                    _br["_batt_pin"] = _bpol
                    _br["_batt_name"] = _bnames.get(_bdev, "")

    # ── łatki ręczne 'device_link' / 'power_rail' (zuken_data_patches):
    # przejście wewnętrzne aparatu spoza raportu (hebel/stycznik/blok —
    # np. A359 ML-RBS: szpilka A <-> B) oraz szyny zasilające z N
    # zaciskami (końcówki oczkowe na wspólnym pręcie — Carnation:
    # RT123+RT132 na jednej szynie, RT133+… na drugiej).
    _bom_dev_map = [None]

    def _bom_devs():
        """Urządzenia z BOM projektu spoza raportu połączeń (np. -F
        skrzynki niewidoczne w eksporcie E3) — fallback łatek."""
        if _bom_dev_map[0] is None:
            m = {}
            try:
                _ci2, _bi2 = _ps_project_ids(cur, ps_code)
                if _bi2:
                    ph = ",".join("?" for _ in _bi2)
                    for _dc, _dcl in cur.execute(
                            "SELECT DISTINCT d.device_code, d.device_clean"
                            " FROM zuken_bom_devices d JOIN zuken_bom_items i"
                            "  ON i.id = d.bom_item_id"
                            f" WHERE i.project_id IN ({ph});",
                            list(_bi2)):
                        m.setdefault(_dcl or clean_device_code(_dc) or "",
                                     set()).add(_dc)
            except sqlite3.OperationalError:
                pass
            _bom_dev_map[0] = m
        return _bom_dev_map[0]

    def _patch_dev(code):
        code = (code or "").strip()
        if not code:
            return ""
        if code in dev_pins:
            return code
        cl = clean_device_code(code) or code
        cands = [d for d in dev_pins
                 if (clean_device_code(d) or d) == cl]
        if len(cands) == 1:
            return cands[0]
        bm = _bom_devs()
        if code in {dc for cs in bm.values() for dc in cs}:
            return code
        bc = sorted(bm.get(cl) or ())
        return bc[0] if len(bc) == 1 else ""

    for _pid, _p in _active_patches(cur, ps_code, "device_link"):
        _dev = _patch_dev(_p.get("device"))
        # device_b: łatka łączy piny DWÓCH aparatów (przełącznik spoza raportu)
        _devb = _patch_dev(_p.get("device_b")) if _p.get("device_b") else _dev
        _pa = str(_p.get("pin_a") or "").strip()
        _pb = str(_p.get("pin_b") or "").strip()
        if _dev and _devb and _pa and _pb:
            adj.setdefault((_dev, _pa), {})
            adj.setdefault((_devb, _pb), {})
            _lbl = ((_p.get("label") or "").strip()
                    or clean_device_code(_dev) or _dev)
            if _devb == _dev:
                _link(_dev, _pa, _pb, "switch", _lbl)
            else:
                _link_nodes((_dev, _pa), (_devb, _pb), "switch", _lbl)
                for _d2 in (_dev, _devb):
                    _c2 = clean_device_code(_d2) or ""
                    if not _CIRCUIT_PASS_RE.match(_c2) and not _CIRCUIT_RT_RE.match(_c2):
                        internal_devs.add(_d2)
    for _pid, _p in _active_patches(cur, ps_code, "power_rail"):
        _lbl = (_p.get("label") or "").strip() or "rail"
        _mems = []
        for _m in (_p.get("members") or []):
            if not isinstance(_m, dict):
                continue
            _md = _patch_dev(_m.get("dev"))
            _mp = str(_m.get("pin") or "1").strip() or "1"
            if _md:
                adj.setdefault((_md, _mp), {})
                _mems.append((_md, _mp))
        for _i in range(len(_mems)):
            for _j in range(_i + 1, len(_mems)):
                _link_nodes(_mems[_i], _mems[_j], "busbar", _lbl)
        for _md, _mp in _mems:
            _mc = clean_device_code(_md) or ""
            if not _CIRCUIT_PASS_RE.match(_mc) and not _CIRCUIT_RT_RE.match(_mc):
                internal_devs.add(_md)

    # ── bloki przyłączeniowe (BOM 'Blok …'): zwora — wszystkie piny bloku
    # i dochodzące do nich przewody to jeden węzeł (hub (blok, ''))
    for _bd in _blocks:
        _bn = [nd for nd in list(adj) if nd[0] == _bd]
        if not _bn:
            continue
        _hub = (_bd, "")
        adj.setdefault(_hub, {})
        _bl = clean_device_code(_bd) or _bd
        for _nd in _bn:
            if _nd != _hub:
                _link_nodes(_nd, _hub, "busbar", _bl)
        internal_devs.add(_bd)

    # ── atrybuty cewki przekaźnika z BOM: tłumienie odrzutu (dioda /
    # rezystor równoległy) i przekaźniki czasowe — diagram rysuje właściwy
    # symbol zamiast diody "na sztywno" przy każdej cewce.
    try:
        if ps_code:
            _attr_rows = cur.execute(
                "SELECT device_code, device_clean, relay_type, description,"
                " function, article_number FROM zuken_ps_relays WHERE ps_code = ? ORDER BY id",
                (ps_code,)).fetchall()
        else:
            _attr_rows = cur.execute(
                "SELECT device_code, device_clean, relay_type, description,"
                " function, article_number FROM zuken_ps_relays ORDER BY id").fetchall()
        _attr = {}
        for _r in _attr_rows:
            _txt = " ".join(str(_r[k] or "") for k in
                            ("relay_type", "description", "article_number")).lower()
            _a = {
                "suppression": ("diode" if re.search(
                                    r"diod|suppress|sperrdiode|freilauf|4RD", _txt)
                                else "resistor" if re.search(
                                    r"resistor|widerstand|rezyst", _txt)
                                else ""),
                "timed": bool(re.search(
                    r"timer|czasow|zeitverz|delay|time[- ]?delay|off[- ]?delay", _txt)),
            }
            _fn = " ".join(str(_r["function"] or "").split()).upper()
            for _k in (_r["device_code"], _r["device_clean"], _fn):
                if _k:
                    _attr.setdefault(_k, _a)
        for _dev, _info in relay_coils.items():
            # przekaźnik w gnieździe (X294/X318/X363): cewka jest kluczowana
            # gniazdem, więc typ dopasowujemy też po funkcji z BOM — tak jak
            # robi to mapowanie gniazdo->K wyżej
            _fns = {(_info.get("function") or "").upper(),
                    ((dev_funcs or {}).get(_dev) or "").upper(),
                    ((dev_funcs or {}).get((_info.get("clean") or "").strip()) or "").upper(),
                    ((dev_funcs or {}).get((_info.get("coil_label") or "").strip()) or "").upper()}
            _a = (_attr.get(_dev)
                  or _attr.get((_info.get("clean") or "").strip())
                  or _attr.get((_info.get("coil_label") or "").strip())
                  or next((_attr[f] for f in _fns if f and f in _attr), None)
                  or next((_attr[tok] for f in _fns
                           for tok in re.findall(r"\bK\d+\b", f)
                           if tok in _attr), None))
            if _a:
                _info["suppression"] = _a["suppression"]
                _info["timed"] = _a["timed"]
    except Exception:
        pass
    return adj, internal_devs, relay_coils


def _evpss_signal_label(sig, parsed, controller="Carnation", module_hint="", phase="", kind_hint=""):
    """Nazwa sygnału -> wyjście/wejście sterownika (dopasowanie przez
    synonimy nazw, z fuzzy-matchingiem dla sufiksów faz .A/.B/.C).
    module_hint: numer modułu z funkcji złącza ('ACETECH OXP3 #1' -> '1'),
    phase: litera z kodu sygnału ('193A' -> 'A') — rozstrzygają remisy
    między równoległymi wyjściami (Defib Bulkhead.A/.B/.C/.D, moduły O1..O3).
    kind_hint: 'input'/'output' z funkcji złącza ('INPUT IXP3' / 'OXP3') —
    złącze wejść nie może być opisane wyjściem o podobnej nazwie.
    Zwraca dict {code, kind, module, function, max_current}."""
    if not sig or not parsed:
        return None
    sig_toks = set(_circuit_tokens(sig))
    if not sig_toks:
        return None

    def _core(toks):
        # Usuń pojedyncze litery fazowe (A, B, C) oraz numery wersji, aby
        # 'Heater Perm Feed' pasowało do 'Heater Feed.A'.
        return {t for t in toks if not re.match(r"^[A-Z]$|^[A-Z]\d+$", t)}

    def _tm(a, b):
        # dodatkowo skróty z raportów sterownika: 'Cam.' ~ 'Camera'
        if _tokens_match(a, b):
            return True
        s, l = sorted((a, b), key=len)
        return len(s) >= 3 and len(l) >= 5 and not s.isdigit() and l.startswith(s)

    def _covers(a, b):
        # pusty zbiór (np. funkcja 'D+' po odrzuceniu liter) niczego nie pokrywa
        return bool(a) and all(any(_tm(tk, x) for x in b) for tk in a)

    def _sig_covered_by(f_toks):
        return _covers(sig_toks, f_toks)

    def _f_covered_by_sig(f_toks):
        return _covers(f_toks, sig_toks)

    def _overlap(f_toks):
        return sum(1 for t in f_toks if any(_tm(t, s) for s in sig_toks))

    def _bonus(raw_toks, raw_module):
        b = 0
        if module_hint:
            m = re.search(r"\bO(\d+)\b", raw_module or "")
            if m and m.group(1) == module_hint:
                b += 50
        if phase and phase in raw_toks:
            b += 20
        return b

    def _fmt_module(raw_module, code, kind):
        # CP20-O3 -> Acetech OUTPUT 3; A103 -> Carnation 1; puste -> controller.
        mod = (raw_module or "").strip()
        m_ac = re.search(r"\bO(\d+)\b", mod) or re.search(r"\bO(\d+)\.", code)
        if m_ac:
            return f"{controller} OUTPUT {m_ac.group(1)}"
        m_carn = re.search(r"\bA?10?(\d)\b", mod)
        if m_carn:
            return f"{controller} {m_carn.group(1)}"
        if mod.upper() in ("INPUT", "INPUTS", "OUTPUT", "OUTPUTS"):
            return f"{controller} {mod.upper().rstrip('S')}"
        return mod if mod else controller

    best = None
    outputs = {} if kind_hint == "input" else (parsed.get("outputs") or {})
    inputs = {} if kind_hint == "output" else (parsed.get("inputs") or {})
    for code, out in outputs.items():
        raw_toks = set(_circuit_tokens(out.get("function") or ""))
        if not raw_toks:
            continue
        f_toks = _core(raw_toks)
        # Sprawdź ścisłe pokrycie oraz pokrycie rdzenia funkcji.
        strict = _f_covered_by_sig(raw_toks) or _sig_covered_by(raw_toks)
        core_match = _covers(f_toks, sig_toks) or _covers(sig_toks, f_toks)
        if not (strict or core_match):
            continue
        score = (_overlap(f_toks) * 100 + min(len(f_toks), len(sig_toks))
                 + _bonus(raw_toks, out.get("module")))
        if best is None or score > best[0]:
            best = (score, {"code": out.get("code") or code, "kind": "output",
                            "module": _fmt_module(out.get("module"), code, "output"),
                            "function": out.get("function") or "",
                            "max_current": out.get("max_current") or ""})
    for code, inp in inputs.items():
        raw_toks = set(_circuit_tokens(inp.get("function") or ""))
        if not raw_toks:
            continue
        f_toks = _core(raw_toks)
        strict = _f_covered_by_sig(raw_toks) or _sig_covered_by(raw_toks)
        core_match = _covers(f_toks, sig_toks) or _covers(sig_toks, f_toks)
        if not (strict or core_match):
            continue
        score = (_overlap(f_toks) * 100 + min(len(f_toks), len(sig_toks))
                 + _bonus(raw_toks, inp.get("module")))
        if best is None or score > best[0]:
            best = (score, {"code": inp.get("code") or code, "kind": "input",
                            "module": _fmt_module(inp.get("module"), code, "input"),
                            "function": inp.get("function") or "",
                            "max_current": ""})
    return best[1] if best else None


def _module_label_from_function(func_text, controller="Sterownik"):
    """Fallbackowa etykieta modułu sterownika na podstawie funkcji BOM
    złącza (np. 'ACETECH OXP3 #3 - right' -> {'module':'Acetech OUTPUT 3', ...})."""
    txt = (func_text or "").upper()
    m = re.search(r"\b(ACETECH|CARNATION|EVPSS|INOMATIC|OXP)\b", txt)
    if not m:
        return None
    brand = m.group(1).title()
    if brand == "Evpss":
        brand = "Carnation EVPSS"
    # Próba wyciągnięcia numeru wyjścia/wejścia, np. OXP3 #3
    out_m = re.search(r"OXP\d*\s*#?\s*(\d+)", txt) or re.search(r"OUTPUT\s*(\d+)", txt)
    # '#1' w 'OXP3 #1' to numer modułu, nie wyjścia — kodu O.x nie zgadujemy
    code = ""
    module = controller if controller.upper() == brand.upper() else f"{controller} {brand}"
    is_input = not out_m and re.search(r"\bINPUTS?\b|\bIXP", txt)
    if out_m:
        module += f" OUTPUT {out_m.group(1)}"
    elif is_input:
        module += " INPUT"
    return {"code": code, "kind": "input" if is_input else "output", "module": module,
            "function": "", "max_current": ""}


def _end_cls(e):
    """Klasa końca ścieżki do grupowania odnóg na diagramie: feed
    (zasilanie), ground (masa), load (odbiornik), coil (sterowanie
    cewką), branch (bezpiecznik/przekaźnik/inne odgałęzienie)."""
    if "coil_pin" in e:
        return "coil"
    if e.get("batt") == "-" or e.get("role") == "gnd":
        return "ground"
    if (e.get("batt") == "+" or e.get("via_stud")
            or e.get("role") in ("source", "terminal")):
        return "feed"
    if e.get("role") == "load":
        return "load"
    return "branch"


def _circuit_end_role(ed, last_row, dev_funcs=None, bom_names=None):
    """Rola końca sieci patrząc od odbiornika:
    gnd (punkt masy), source (moduł EVPSS/OPM), terminal (zacisk/stud),
    fuse, relay, load (inny odbiornik — rozgałęzienie).
    Złącza oznaczone w BOM jako moduły sterownika (Acetech/Carnation/...)
    traktujemy jako źródło zasilania."""
    d = (ed or "").upper()
    c = (clean_device_code(ed) or "").upper()
    # koniec sieci na biegunie akumulatora (syntetyczna krawędź z
    # _ps_battery_studs): '-' to masa, '+' to źródło zasilania
    if isinstance(last_row, dict) and last_row.get("_internal") == "battery":
        return "gnd" if last_row.get("_batt_pin") == "-" else "source"
    if "+GND" in d:
        return "gnd"
    if _CIRCUIT_MODULE_RE.match(c):
        return "source"
    if _CIRCUIT_RELAY_RE.match(c):
        return "relay"
    info = ((dev_funcs or {}).get(ed) or (dev_funcs or {}).get(c) or "").upper()
    # minus bieguna to dopisek na końcu funkcji ('Fluid Warmer -', 'PIR-') —
    # myślnik w środku ('NOT START - 12V', 'ACETECH - OXP3') to separator
    is_gnd_by_func = (any(k in info for k in
                          ("GND", "GROUND", "MASSA", "MASOWA", "MINUS", "NEG"))
                      or info.rstrip().endswith("-"))
    if _CIRCUIT_RT_RE.match(c):
        sig = ""
        if last_row is not None:
            try:
                sig = (last_row["signal"] or "").upper()
            except Exception:
                sig = ""
        return "gnd" if ("GND" in sig or is_gnd_by_func) else "terminal"
    if _CIRCUIT_FUSE_RE.match(c):
        return "gnd" if is_gnd_by_func else "fuse"
    # Złącze modułu sterownika: np. X396/X397 z funkcją "ACETECH OXP3 #3 ..."
    info = (dev_funcs or {}).get(ed) or (dev_funcs or {}).get(c) or \
           (bom_names or {}).get(c) or ""
    if c.startswith("X") and _CIRCUIT_CTRL_CONN_KEYWORDS.search(info):
        return "source"
    return "load"


_GROUND_POINT_FUNC_RE = re.compile(r"\b(GND|GROUND|MASA|MASY|CHASSIS|EARTH)\b", re.IGNORECASE)


def _is_ground_point(end):
    """Koniec śledzenia to punkt masy nadwozia (zacisk RT 'GND BSI',
    'GND CHASSIS LEFT' lub urządzenie w lokalizacji +GND), a nie minus
    innego odbiornika na wspólnej sieci masy."""
    if "+GND" in (end.get("device") or "").upper():
        return True
    return bool(_CIRCUIT_RT_RE.match(end.get("clean") or "")
                and _GROUND_POINT_FUNC_RE.search(end.get("function") or ""))


def _cross_section_val(row):
    try:
        return float(str((row["cross_section"] if row else "") or "0")
                     .replace(",", ".").replace("mm²", "").replace("mm2", "").strip() or 0)
    except (ValueError, TypeError, KeyError, IndexError):
        return 0.0


def _path_min_cross_section(hops):
    """Najcieńszy przewód na odcinku ścieżki (hopy z _wire_hop)."""
    vals = [_cross_section_val(h) for h in hops if not h.get("internal")]
    return min(vals) if vals else 0.0


def _thickest_wire_end(adj, start, pass_fn, max_steps=40):
    """Ścieżka od pinu masy wzdłuż najgrubszego przewodu: na każdym łączeniu
    (Splice) wybieramy przewód o największym przekroju — to on biegnie do
    punktu masowego. Zatrzymuje się na urządzeniu nieprzechodnim/liściu.
    Remis najgrubszych (U31: cztery przewody 10 mm²) — sprawdzamy każdą
    gałąź i bierzemy najkrótszą dochodzącą do końca.
    Zwraca ((device, pin), [(a, b, wiersz)]) albo None."""
    def _walk(cur, path, visited, depth):
        if cur != start and not pass_fn(cur):
            return cur, path
        nbrs = [(n, r) for n, r in adj.get(cur, {}).items()
                if n not in visited and not (isinstance(r, dict) and r.get("_internal"))]
        if not nbrs or depth >= max_steps:
            return (cur, path) if path and not nbrs else None
        best_cs = max(_cross_section_val(r) for _n, r in nbrs)
        # przewód cieńszy niż dopływ nie prowadzi do punktu masowego
        if best_cs <= 0 or (path and best_cs < _cross_section_val(path[-1][2])):
            return None
        best = None
        for n, r in nbrs:
            if _cross_section_val(r) != best_cs:
                continue
            res = _walk(n, path + [(cur, n, r)], visited | {n}, depth + 1)
            if res and (best is None or len(res[1]) < len(best[1])):
                best = res
        return best

    return _walk(start, [], {start}, 0)


def _trace_circuit_impl(ps_code, query, lang="pl"):
    """Pełna ścieżka obwodu dla zapytania diagnostycznego.
    q: kod urządzenia ('X63', 'X63:1'), nazwa sygnału/odbiornika
    ('12V SOCKET 3', 'gniazdo 12v 3', 'rear blues') lub wyjście EVPSS ('O2.12').
    Zwraca odbiorniki z pinami podzielonymi na tor zasilania i masy,
    z przeskokami (nr/kolor/przekrój/długość przewodu) i rozgałęzieniami."""
    init_zuken_tables()
    q = (query or "").strip()
    if not q:
        return {"ok": False, "loads": []}

    conn = get_db()
    cur = conn.cursor()
    conn_ids, bom_ids = _ps_project_ids(cur, ps_code)
    adj = _wire_adjacency(cur, conn_ids)
    if not adj:
        conn.close()
        return {"ok": False, "loads": []}
    glossary = get_glossary_dict()
    dev_funcs = _device_function_map(cur, bom_ids)
    bom_names = _device_bom_name_map(cur, bom_ids)
    block_devs_map = _ps_block_devices(cur, bom_ids)
    block_cleans = {clean_device_code(d) or d for d in block_devs_map}

    def _is_stud_hop(h):
        # szpilka bloku (zwora) to zwykły węzeł toru, nie szpilka aparatu
        return (h.get("internal") == "stud"
                and h.get("from_clean") not in block_cleans
                and h.get("to_clean") not in block_cleans)

    adj, internal_devs, relay_coils = _circuit_extend_adjacency(
        cur, adj, ps_code, dev_funcs, bom_names)
    splice_devs = _splice_bom_devices(cur, bom_ids)
    _deg_by_dev = {}
    for (_dn, _nn) in adj.items():
        _deg_by_dev[_dn[0]] = _deg_by_dev.get(_dn[0], 0) + len(_nn)

    def _is_cust_splice(ed):
        # splice z co najwyżej jednym przewodem: przygotowanie pod
        # okablowanie dokładane przez klienta (np. =CAB+MIK-U1..U7).
        # Sloty bezpieczników (też 'Generic splice' w BOM) odpadają, bo
        # rozszerzenie grafu dokłada im krawędzie wewnętrzne.
        return (ed in splice_devs and ed not in internal_devs
                and _deg_by_dev.get(ed, 0) <= 1)
    # indeksy przekaźników: nazwa -> urządzenie i węzły styków roboczych
    # (końce krawędzi wewnętrznych 'relay') — do zapytań 'K1', 'K3' itd.
    relay_clean2dev = {}
    relay_contacts = {}
    relay_edges = {}      # relay_dev -> [(węzeł_a, węzeł_b, wiersz)] styków roboczych
    node_relay = {}       # (dev, pin) styku albo cewki -> relay_dev
    for rdev, rinfo in relay_coils.items():
        rc = (rinfo.get("clean") or "").strip().upper()
        if rc:
            relay_clean2dev.setdefault(rc, rdev)
        for cnd in rinfo.get("coil_nodes") or ():
            node_relay.setdefault(cnd, rdev)
    rail_nodes = set()
    rail_elems = set()
    rail_members = {}
    for rd_node, rd_nbrs in adj.items():
        for rd_nb, rd_row in rd_nbrs.items():
            if not (isinstance(rd_row, dict) and rd_row.get("_rail_rail")):
                continue
            rail_nodes.add(rd_row["_rail_rail"])
            rail_elems.add(rd_row["_rail_elem"])
            _mm = rail_members.setdefault(rd_row["_rail_rail"], {})
            _el = rd_row["_rail_elem"]
            if rd_node[0] == rd_row["_rail_rail"]:
                _other = rd_nb
            elif rd_nb[0] == rd_row["_rail_rail"]:
                _other = rd_node
            else:
                _other = None
            if _other is not None and _other[0] != _el:
                # kołek strony szyny (slot -U) — dokładamy go do odnogi
                # elementu, żeby widać było, przez którą szpilkę wisi
                _mm[_el] = _other
            else:
                _mm.setdefault(_el, (_el, ""))
    # styki/cewki przekaźników: mapa węzeł -> przekaźnik i lista krawędzi
    # styków (osobny przebieg — wcześniej siedziało w pętli _rail_rail
    # po `continue` i nigdy się nie wypełniało)
    for (rd_d, rd_p), rd_nbrs in adj.items():
        for rd_nb, rd_row in rd_nbrs.items():
            rdv = rd_row.get("_relay_dev") if isinstance(rd_row, dict) else ""
            if not rdv:
                continue
            relay_contacts.setdefault(rdv, set()).add((rd_d, rd_p))
            node_relay.setdefault((rd_d, rd_p), rdv)
            if (rd_d, rd_p) < rd_nb:
                relay_edges.setdefault(rdv, []).append(((rd_d, rd_p), rd_nb, rd_row))
    sig_nodes = _signal_node_map(cur, conn_ids)
    # kierunki przepływu ze strzałek referencji pozaarkuszowych schematu:
    # (clean, pin) -> 'in' (strzałka na aparat = jego zasilanie/wejście)
    # albo 'out' (strzałka od aparatu = wyjście zasilające sieć)
    arrow_dirs = {}
    try:
        _arow = _ps_fuse_schematic_row(cur, ps_code)
        if _arow:
            _apath = resolve_kb_filepath(_arow["filepath"], heal_db=True)
            for _ae in _pdf_schematic_arrowdirs(_arow["id"], _apath,
                                                _arow["file_mtime"]):
                if _ae.get("device_clean") and _ae.get("pin"):
                    arrow_dirs[(_ae["device_clean"], str(_ae["pin"]))] = _ae["direction"]
    except Exception:
        arrow_dirs = {}
    # grupy tokenów zapytania z aliasami firmowymi (NAK, zapalniczka…)
    groups = _query_token_groups(q, cur)
    ctrl = get_controller_diagnostic_info(ps_code, q, lang=lang) or {}

    def _is_pass(nd):
        c = clean_device_code(nd[0]) or ""
        if _CIRCUIT_PASS_RE.match(c):
            return True
        # zaciski rozdzielcze (RT) sa przechodnie — ciagniemy sciezke
        # dalej, az do stycznika/bezpiecznika/zrodla; punkty masy (+GND)
        # pozostaja koncami, zeby nie rozwijac calej sieci mas
        if _CIRCUIT_RT_RE.match(c) and "+GND" not in (nd[0] or "").upper():
            return True
        return nd[0] in internal_devs

    pass_fn = _is_pass

    # ── 1. Rozpoznanie zapytania ────────────────────────────────
    dev_q = pin_q = ""
    mp = re.match(r"^(.+?)\s*(?::|\s+pin\s*|\s+pin|\s+)(\d+[A-Za-z']*)\s*$",
                  q, re.IGNORECASE)
    if mp:
        dev_q, pin_q = mp.group(1).strip(), mp.group(2).strip()
    else:
        dev_q = q
    if "-" in dev_q:
        dev_q = dev_q.rsplit("-", 1)[-1]
    dev_q = dev_q.strip().upper()

    # łatki 'device_location' (schema_audit): urządzenie z BOM bez oznaczenia
    # lokalizacji rozwiązujemy na pełny kod z łatki (np. -A359 -> =BOX+TWR-A359)
    if dev_q:
        try:
            for _pid, _p in _active_patches(cur, ps_code, "device_location"):
                _fc = (_p.get("full_code") or "").strip()
                _dv = (_p.get("device") or "").strip()
                if not _fc or not _dv:
                    continue
                if dev_q in ((clean_device_code(_dv) or "").upper(),
                             _dv.split("-")[-1].upper()):
                    dev_q = _fc.split("-")[-1].upper()
                    break
        except sqlite3.OperationalError:
            pass

    dev_nodes = {}
    if dev_q:
        # dokładny sufiks aparatu — obsługuje primy (X300' -> =CAB+TWL-X300')
        # i od razu odfiltrowuje drugą połówkę pary wtyk-gniazdo (tor
        # przelotowy rysuje obie, druga karta byłaby dublem)
        for (ndev, npin) in adj.keys():
            if (ndev or "").split("-")[-1].upper() == dev_q:
                dev_nodes.setdefault(ndev, set()).add(npin)
        if not dev_nodes:
            for (ndev, npin) in adj.keys():
                if (clean_device_code(ndev) or "").upper() \
                        == dev_q.rstrip("'\""):
                    dev_nodes.setdefault(ndev, set()).add(npin)
            if len(dev_nodes) > 1:
                # kilka aparatów o tym clean (para X300/X300' lub nazwa
                # powtórzona w lokalizacjach): prim z zapytania -> prim,
                # inaczej baza, w ostateczności pierwszy alfabetycznie
                want_prime = dev_q.endswith(("'", '"'))
                exact = [d for d in dev_nodes
                         if (d or "").split("-")[-1].upper()
                            .endswith(("'", '"')) == want_prime]
                keep = sorted(exact or dev_nodes, key=_natural_sort_key)[0]
                dev_nodes = {keep: dev_nodes[keep]}
        if not dev_nodes:
            alt = (dev_q + pin_q).upper() if pin_q else ""
            for (ndev, npin) in adj.keys():
                c = (clean_device_code(ndev) or "").upper()
                if c == dev_q + "'" or (alt and c == alt):
                    dev_nodes.setdefault(ndev, set()).add(npin)
            if alt and dev_nodes:
                pin_q = ""
    # pozycja bezpiecznika w skrzynce niewidoczna w raporcie połączeń
    # ('COMMS IGN A1' — wykryta geometrią PDF): rozwiąż na złącze
    # wyjściowe jej toru; etykieta 'COMMS IGN A1 5A' trafia do tytułu.
    box_fuse_label = ""
    if dev_q and not dev_nodes:
        try:
            _qd = re.sub(r"\b[A-Z](\d+)\b", r"\1", dev_q)  # 'A1'->'1'
            _bf = cur.execute("""
                SELECT box_name, cell, rating, out_dev, out_signal
                FROM zuken_ps_box_fuses
                WHERE (? = '' OR ps_code = ?)
                  AND (UPPER(box_name || ' ' || cell) IN (?, ?)
                       OR UPPER(box_name || ' ' || cell)
                          = UPPER(? || ' ' || ?))
                ORDER BY CASE WHEN out_dev != '' THEN 0 ELSE 1 END, id
                LIMIT 1""", (ps_code or "", ps_code or "", dev_q, _qd,
                             dev_q, pin_q)).fetchone()
        except Exception:
            _bf = None
        if _bf is not None:
            box_fuse_label = "{} {} {}".format(
                _bf["box_name"], _bf["cell"] or "?",
                _bf["rating"] or "").strip()
            if _bf["out_signal"]:
                box_fuse_label += " → " + _bf["out_signal"]
            if _bf["out_dev"]:
                dev_q = clean_device_code(_bf["out_dev"]).upper()
                pin_q = ""
                for (ndev, npin) in adj.keys():
                    if (ndev or "").split("-")[-1].upper() == dev_q:
                        dev_nodes.setdefault(ndev, set()).add(npin)
    # przekaźnik/stycznik spoza raportu połączeń ('K1' w Walii — styki to
    # osobne zaciski RT, cewka osobne złącze): zasiej pierwszy styk
    # roboczy — tor przejdzie przez styk, a sekcja cewki dołączy się
    # sama przez relay_dev na krawędzi wewnętrznej
    func_label = ""
    # przekaźniki do narysowania w widoku przekaźnika: obwody przełączane
    # 30->87 / 30->87a + obwód cewki (zapytanie o przekaźnik, jego gniazdo
    # albo przewód dochodzący wyłącznie do styków/cewki przekaźnika)
    relay_view_devs = []
    # bezpiecznik znany tylko z zestawu PS ('F51' — przewody raportu są
    # na oprawce '=BOX+TWR-FH51', element -F nie występuje w grafie):
    # zasiej piny oprawki z holder_code, tor przejdzie przez wewnętrzną
    # krawędź 'fuse' dokładaną w _circuit_extend_adjacency.
    # fuse_miss: bezpiecznik rozpoznany, ale oprawka nie jest okablowana
    # (duże topiki F10/F17 spoza raportu) — nie zgadujemy po sygnałach.
    fuse_miss = False
    fuse_rows = []
    fuse_term_devs = []
    fuse_bars = {}
    _rails = None
    _fdisp = []

    def _fuse_disp(cur2):
        """(fuse_of, ratings) — leniwe parowanie oprawka -> osadzony
        bezpiecznik (F19 w FH15); przed zamknięciem conn z głównym
        kursorem, w post-procesie odpowiedzi ze świeżym."""
        if not _fdisp:
            _fdisp.append(_fuse_holder_fuses(cur2, conn_ids, ps_code, adj,
                                             rails=_rails))
        return _fdisp[0]

    if dev_q:
        try:
            fuse_rows = cur.execute(
                "SELECT device_clean, device_code, holder_code, rating, circuits"
                " FROM zuken_ps_fuses"
                " WHERE UPPER(device_clean) = ?"
                "   AND (? = '' OR ps_code = ?) ORDER BY id",
                (dev_q, ps_code or "", ps_code or "")).fetchall()
        except Exception:
            fuse_rows = []
    if fuse_rows and not dev_nodes:
        holder_codes = {(fr["holder_code"] or "").strip()
                        for fr in fuse_rows if (fr["holder_code"] or "").strip()}
        # dokładny kod oprawki (raport okablowuje -FH, nie element -F)
        for (ndev, npin) in adj.keys():
            if (ndev or "") in holder_codes:
                dev_nodes.setdefault(ndev, set()).add(npin)
        if not dev_nodes:
            # sufiks oprawki — tylko gdy nie prowadzi w obcą lokalizację:
            # holder bez prefiksu ('-FH19') albo urządzenie raportu bez
            # prefiksu, i jednoznacznie. Dopasowanie gołego '-FH12' do
            # '=CAB+MIK-FH12' przy deklarowanym '=BOX+TWR-FH12' brało
            # obwód skrzynki MIK za tor tego bezpiecznika.
            sufs = {h.split("-")[-1].upper() for h in holder_codes}
            bare = any(not h.startswith("=") for h in holder_codes)
            suf_devs = {}
            for (ndev, _np) in adj.keys():
                suf = (ndev or "").split("-")[-1].upper()
                if suf in sufs and (bare or not (ndev or "").startswith("=")):
                    suf_devs.setdefault(suf, set()).add(ndev)
            ok_devs = {next(iter(ds)) for ds in suf_devs.values()
                       if len(ds) == 1}
            for (ndev, npin) in adj.keys():
                if ndev in ok_devs:
                    dev_nodes.setdefault(ndev, set()).add(npin)
        if not dev_nodes:
            # oprawka przewodowa innego numeru niż element (F20 w FH1,
            # F19 w FH15) — parowanie -F -> -FH z geometrii schematu;
            # uchwyty Mega/MIDI -U jak dotąd (oba zaciski = jeden węzeł;
            # element -F nie występuje w raporcie: F10 -> U8, F17 -> U2)
            _rails = _ps_fuse_rails(cur, conn_ids, ps_code, adj)
            seeds = []
            _fh = (_rails.get("holders") or {}).get(dev_q)
            if _fh:
                seeds.append(_fh)
            seeds += list((_rails.get("slots") or {}).get(dev_q) or ())
            for sd in seeds:
                for (ndev, npin) in adj.keys():
                    if ndev == sd:
                        dev_nodes.setdefault(ndev, set()).add(npin)
            # element w raporcie z prądem w nazwie: -F8_3A
            _rd = (_rails.get("rated") or {}).get(dev_q)
            if _rd:
                for (ndev, npin) in adj.keys():
                    if ndev == _rd:
                        dev_nodes.setdefault(ndev, set()).add(npin)
            # element -F<n>_BOX: gniazdo to piny nA/nB urządzenia-skrzynki -A
            _bp = (_rails.get("box_pins") or {}).get(dev_q)
            if _bp:
                for (ndev, npin) in adj.keys():
                    if ndev == _bp[0] and npin in _bp[1]:
                        dev_nodes.setdefault(ndev, set()).add(npin)
            # oprawka przezroczysta dla raportu — końce jej przewodów (-RT)
            _tm = list((_rails.get("terms") or {}).get(dev_q) or ())
            # szyna-zwora na schemacie: {terminal: {side,pin,node,label,
            # taps,sibs}} — wszystkie odczepy szyny są też seedami toru
            fuse_bars = dict((_rails.get("bars") or {}).get(dev_q) or {})
            for _bi in fuse_bars.values():
                for _bt in (_bi.get("taps") or ()):
                    if _bt not in _tm:
                        _tm.append(_bt)
            fuse_term_devs = [td for td in _tm
                              if any(ndev == td for (ndev, _p) in adj)]
            for td in _tm:
                for (ndev, npin) in adj.keys():
                    if ndev == td:
                        dev_nodes.setdefault(ndev, set()).add(npin)
    if fuse_rows:
        fr0 = next((fr for fr in fuse_rows
                    if (fr["holder_code"] or "").strip()), fuse_rows[0])
        rating = (fr0["rating"] or "").strip()
        circ = (fr0["circuits"] or "").strip()
        if _FUSE_HOLDER_RE.match(dev_q):
            # zapytanie o OPRAWKĘ: 'rating' w jej wierszu to katalogowy
            # limit gniazda ('up to 30A'), nie osadzony bezpiecznik —
            # pokazujemy faktyczny element -F (F19 20A) z parowania
            # geometrii schematu
            _of, _rt = _fuse_disp(cur)
            fc = next((_of[d] for d in sorted(
                dev_nodes, key=_natural_sort_key) if d in _of), "")
            if not fc:
                fc = next((_of[d] for d in _of
                           if (clean_device_code(d) or "") == dev_q), "")
            ftxt = (fc + (f" {_rt[fc]}" if _rt.get(fc) else "")) if fc else ""
            func_label = (dev_q + (f" \u2192 {ftxt}" if ftxt else "")
                          + (f" ({circ})" if circ else ""))
        else:
            func_label = (dev_q + (f" {rating}" if rating else "")
                          + (f" ({circ})" if circ else ""))
        fuse_miss = not dev_nodes
    if not func_label and dev_nodes and _FUSE_HOLDER_RE.match(dev_q or ""):
        # oprawka bez wiersza w zestawie bezpieczników — dopnij osadzony -F
        _of, _rt = _fuse_disp(cur)
        fc = next((_of[d] for d in sorted(
            dev_nodes, key=_natural_sort_key) if d in _of), "")
        if fc:
            func_label = f"{dev_q} \u2192 {fc}" + (
                f" {_rt[fc]}" if _rt.get(fc) else "")
    if not dev_nodes and dev_q:
        rdev = relay_clean2dev.get(dev_q)
        if not rdev:
            mk = re.search(r"\bK\d+[A-Z]*\b", dev_q)
            rdev = relay_clean2dev.get(mk.group(0)) if mk else ""
        if rdev and (relay_edges.get(rdev) or (relay_coils.get(rdev) or {}).get("coil_nodes")):
            rinfo = relay_coils.get(rdev) or {}
            relay_view_devs.append(rdev)
            pin_q = ""
            func_label = (f"{rinfo.get('clean') or dev_q}"
                          + (f" ({rinfo['function']})"
                             if rinfo.get("function") else ""))
    elif dev_nodes:
        # gniazdo przekaźnika (X241 'HORN RING'): wszystkie piny to styki
        # albo cewka -> zamiast 'odbiornika' rysujemy sam przekaźnik
        for ndev in sorted(dev_nodes, key=_natural_sort_key):
            pins = dev_nodes[ndev]
            if pin_q:
                pins = {p for p in pins if p.upper() == pin_q.upper()} or pins
            rds = {node_relay.get((ndev, p)) for p in pins}
            if None not in rds:
                for rd in sorted(rds, key=_natural_sort_key):
                    if rd not in relay_view_devs:
                        relay_view_devs.append(rd)
        if relay_view_devs:
            dev_nodes = {}
    # opis odbiornika bez kodu i bez pasującego sygnału ('gniazdo 7/12V',
    # 'gniazdo NAK'): szukaj po funkcji urządzenia z BOM rozszerzonej
    # o opis pozycji i tokeny pełnego kodu (lokalizacja +NAK itd.)
    if (not dev_nodes and not relay_view_devs and not fuse_miss
            and not _match_signals(q, sig_nodes, groups=groups)):
        by_clean = {}
        for (ndev, npin) in adj:
            by_clean.setdefault((clean_device_code(ndev) or ndev).upper(), {}) \
                    .setdefault(ndev, set()).add(npin)
        dev_hay = {}
        for k in dev_funcs:
            c = (clean_device_code(k) or k).upper()
            dev_hay.setdefault(c, []).append(k)
        for c, n in (bom_names or {}).items():
            if c:
                dev_hay.setdefault(c.upper(), []).append(n)
        f_hits, f_wired = _match_devices_by_function(
            q, dev_funcs, by_clean, dev_hay=dev_hay, groups=groups)
        for c in f_wired:
            for ndev, pins in by_clean[c].items():
                dev_nodes.setdefault(ndev, set()).update(pins)
        if dev_nodes:
            pin_q = ""
            func_label = ", ".join(f"{c} ({f})" for c, f in f_hits)
            if set(f_wired) - {c for c, _ in f_hits}:
                func_label += " \u2192 " + ", ".join(f_wired)
    # urządzenie spoza raportu połączeń (=BOM-...): opis BOM jako
    # dodatkowy trop do sygnału (np. A313 -> 'ProCar ... USB socket')
    bom_descs = []
    wire_nodes = set()
    if dev_q and not dev_nodes and not relay_view_devs and not fuse_miss:
        bom_descs = _bom_device_descriptions(cur, bom_ids, dev_q)
        wire_nodes = _wire_number_nodes(cur, conn_ids, q)
        # numer przewodu istnieje tylko jako napis przy etykiecie -RT
        # na schemacie (eksport E3 go pomija, np. '34163' = RT3↔RT111)
        if re.fullmatch(r"[0-9][0-9A-Z_.'\-]*", q.strip()):
            wire_nodes |= (_ps_wire_label_nodes(
                cur, conn_ids, ps_code, adj)
                .get(q.strip().upper()) or set())
    # bezpieczniki o prądzie == zapytanie ('30A' ~ '30 A' ~ '7,5A') —
    # chipy alternatyw przy niejednoznacznym numerze; liczone tu, bo
    # potrzebne też przy pustej odpowiedzi ('150A' → nic nie trafia,
    # ale chip F9 150A ratuje)
    rated_rows = []
    qn_rate = re.sub(r"[^0-9.,]", "", q.strip()).replace(",", ".").rstrip(".")
    if (qn_rate and re.fullmatch(r"[0-9][0-9A-Z.,]*A?", q.strip(),
                                 re.IGNORECASE)):
        try:
            for r in cur.execute(
                    "SELECT device_clean, rating FROM zuken_ps_fuses"
                    " WHERE (? = '' OR ps_code = ?) ORDER BY id",
                    (ps_code or "", ps_code or "")):
                rn = re.sub(r"[^0-9.,]", "", r["rating"] or "") \
                    .replace(",", ".").rstrip(".")
                if rn and rn == qn_rate:
                    rated_rows.append(
                        (r["device_clean"], (r["rating"] or "").strip()))
        except Exception:
            rated_rows = []
    conn.close()

    resolved = {"kind": "", "label": q}
    seed_devices = []
    evpss = None
    more_signals = []

    if relay_view_devs:
        resolved = {"kind": "relay",
                    "label": func_label or (dev_q + ((":" + pin_q) if pin_q else ""))}
    elif dev_nodes:
        resolved = {"kind": "device",
                    "label": func_label or box_fuse_label
                             or (dev_q + ((":" + pin_q) if pin_q else ""))}
        for ndev in sorted(dev_nodes, key=_natural_sort_key):
            pins = sorted(dev_nodes[ndev], key=_natural_sort_key)
            if pin_q:
                m = [p for p in pins if p.upper() == pin_q.upper()]
                if m:
                    pins = m
            seed_devices.append((ndev, pins))
    elif fuse_miss:
        # bezpiecznik z zestawu, ale oprawka bez przewodów w raportach
        # (np. F10/F17) — karta bez toru zamiast błędnego diagramu
        resolved = {"kind": "device",
                    "label": func_label or dev_q}
    else:
        sig_matches = _match_signals(q, sig_nodes, groups=groups)
        if wire_nodes:
            # numer przewodu ('66A') — dokładne trafienie idzie na początek
            wkey = next((s for s in sig_nodes if s.upper() == q.upper()), q.upper())
            sig_nodes[wkey] = set(sig_nodes.get(wkey) or ()) | wire_nodes
            sig_matches = [wkey] + [s for s in sig_matches if s != wkey]
        via_dev = ""
        if not sig_matches and bom_descs:
            sig_matches = _match_signals_by_desc(bom_descs, sig_nodes)
            if sig_matches:
                via_dev = dev_q
        if not sig_matches:
            evpss_items = (ctrl.get("relevant_outputs") or []) + \
                          (ctrl.get("relevant_inputs") or [])
            for out in evpss_items:
                for s in _match_signals(out.get("function") or "", sig_nodes):
                    if s not in sig_matches:
                        sig_matches.append(s)
        if not sig_matches:
            qu = q.upper()
            sig_matches = [s for s in sig_nodes if qu in s.upper()][:6]
        if not sig_matches:
            return {"ok": True, "query": q, "resolved": resolved,
                    "loads": [], "candidates": [],
                    "alternates": [
                        {"kind": "fuse", "q": cl,
                         "label": f"{cl} {rt}".strip()}
                        for cl, rt in sorted(
                            rated_rows,
                            key=lambda kv: _natural_sort_key(kv[0]))][:8]}

        sig_names = list(dict.fromkeys(
            (r["signal_name"] or "").strip()
            for sig in sig_matches[:4]
            for nd in (sig_nodes.get(sig) or set())
            for r in (adj.get(nd) or {}).values()
            if (r["signal_name"] or "").strip()
        ))
        evpss = _circuit_evpss_for_signal(sig_matches[0], ctrl, signal_names=sig_names)
        used_sigs, load_devs, all_terms = [], [], []
        wire_seed = False
        for sig in sig_matches[:4]:
            nodes = sig_nodes.get(sig) or set()
            terms = []
            for nd in nodes:
                if not pass_fn(nd) or len(adj.get(nd, {})) <= 1:
                    terms.append(nd)
            all_terms.extend(terms)
            # gniazdo przekaźnika (styk/cewka) nie jest odbiornikiem
            loads_here = [nd for nd in terms if nd not in node_relay
                          and _circuit_end_role(nd[0], None, dev_funcs, bom_names) == "load"]
            if not loads_here:
                continue
            used_sigs.append(sig)
            for nd in sorted(loads_here,
                             key=lambda n: (_natural_sort_key(n[0]),
                                            _natural_sort_key(n[1]))):
                if all(nd[0] != ld for ld in load_devs):
                    load_devs.append(nd[0])
        more_signals = sig_matches[4:]
        if not load_devs:
            # przewód bez odbiornika na końcach, a dochodzący do styku/cewki
            # przekaźnika (66A: X53 -> X241:30) — rysujemy przekaźnik
            for sig in sig_matches[:4]:
                for nd in sorted(sig_nodes.get(sig) or (),
                                 key=lambda n: (_natural_sort_key(n[0]),
                                                _natural_sort_key(n[1]))):
                    rd = node_relay.get(nd)
                    if rd and rd not in relay_view_devs:
                        relay_view_devs.append(rd)
                if relay_view_devs:
                    used_sigs.append(sig)
                    break
        if load_devs:
            # zapytanie o konkretny numer przewodu ('177A1', '1130') —
            # zasiej tylko piny, na które ten przewód ląduje; inaczej
            # pierwszy pin 'feed' z własnego przewodu (177A na X133:3)
            # przejmował diagram, a pytany pin schodził na bocznicę.
            # Zapytanie opisowe / nazwa sygnału zostawia wszystkie piny
            # odbiornika (kontekst: masa i pozostałe obwody aparatu).
            wire_like = (re.fullmatch(r"[0-9][0-9A-Z_.'\-]*", q.strip())
                         and any(s.upper() == q.upper() for s in used_sigs))
            sig_pins = {}
            if wire_like:
                for s in used_sigs:
                    for (sd, sp) in (sig_nodes.get(s) or set()):
                        if sp:
                            sig_pins.setdefault(sd, set()).add(sp)
            for d in load_devs[:12]:
                if d in sig_pins:
                    pins = sorted(sig_pins[d], key=_natural_sort_key)
                else:
                    pins = sorted({p for (dd, p) in adj if dd == d},
                                  key=_natural_sort_key)
                seed_devices.append((d, pins[:16]))
        elif not relay_view_devs:
            seed_terms = all_terms
            if not seed_terms:
                # przewód o dokładnym numerze ('394', '30A') — końce to
                # węzły przelotowe (-RT/-SP odfiltrowane z 'terms'), więc
                # siejemy prosto z węzłów sygnału: każdy koniec przewodu
                # śledzi swój obwód (np. 394: RT84→cewka K1, RT85→szyna U8)
                wq = q.strip().upper()
                if re.fullmatch(r"[0-9][0-9A-Z_.'\-]*", wq):
                    for s in sig_matches[:2]:
                        if s.upper() == wq:
                            seed_terms = [
                                nd for nd in (sig_nodes.get(s) or set())
                                if adj.get(nd)]
                            wire_seed = bool(seed_terms)
                            break
            for nd in sorted(seed_terms,
                             key=lambda n: (_natural_sort_key(n[0]),
                                            _natural_sort_key(n[1])))[:12]:
                seed_devices.append((nd[0], [nd[1]]))
        label = ", ".join(used_sigs or sig_matches[:1])
        if relay_view_devs:
            label += " \u2192 " + ", ".join(
                (relay_coils.get(rd) or {}).get("clean") or clean_device_code(rd) or rd
                for rd in relay_view_devs)
        resolved = {"kind": "signal",
                    "label": f"{via_dev} \u2192 {label}" if via_dev else label}
        if (sig_matches and sig_matches[0].upper() == q.strip().upper()
                and re.fullmatch(r"[0-9][0-9A-Z_.'\-]*", q.strip())):
            resolved["wire"] = 1

    # ── 2. Śledzenie pinów ──────────────────────────────────────
    def _ground_end(ed, path):
        ec = clean_device_code(ed) or ed
        return (_circuit_end_role(ed, path[-1][2] if path else None,
                                  dev_funcs, bom_names) == "gnd"
                and _is_ground_point({"device": ed, "clean": ec,
                                      "function": dev_funcs.get(ed) or dev_funcs.get(ec)
                                      or bom_names.get(ec) or ""}))

    loads_out = []
    for ndev, pins in seed_devices[:14]:
        clean = clean_device_code(ndev) or ndev
        pins_out = []
        for npin in pins[:16]:
            node = (ndev, npin)
            if not adj.get(node):
                continue
            # element topikowy (oprawka FH/F, tulejka FR, rozdzielacz U):
            # krawędź wewnętrzna zwiera piny — każdy pin prowadzimy tylko
            # swoją stroną obwodu, bez przechodzenia przez sam element;
            # sąsiednie bezpieczniki na szynie kończą gałąź (pokazujemy
            # 'szyna zasila też F52...'), a nie wchodzimy w ich obwody
            pin_ban = ()
            pfn = pass_fn
            if _CIRCUIT_FUSE_RE.match(clean):
                pin_ban = {(ndev, p) for p in (dev_nodes.get(ndev) or pins)
                           if p != npin}

                def pfn(nd, _pf=pass_fn):
                    if not _pf(nd):
                        return False
                    c2 = clean_device_code(nd[0]) or ""
                    if not _CIRCUIT_FUSE_RE.match(c2):
                        return True
                    # jednopinowe uchwyty -U są w raporcie węzłami-złączami
                    # (oba zaciski to jeden węzeł) — przechodzimy; węzły
                    # elementów/szyn syntetycznych też są przechodnie
                    return (nd[0] in rail_nodes or nd[0] in rail_elems
                            or bool(re.match(r"^U\d", c2)))
            ends = _wire_net_paths(adj, node, banned=pin_ban, max_nodes=800,
                                   max_ends=32, pass_fn=pfn)
            _hit_cap = len(ends) >= 32
            if rail_nodes:
                # szyna zbiorcza: po wejściu na szynę tor może iść tylko w
                # jej fizyczne odczepy (kołki slotów, terminale) i w element
                # zasilający (feed) — przejście PRZEZ element innego członka
                # to obcy obwód, a nie odnoga tej szyny
                def _rail_violation(path):
                    seen_rail = set()
                    for a, b, row in path:
                        if not (isinstance(row, dict)
                                and row.get("_rail_rail")):
                            continue
                        R = row["_rail_rail"]
                        feed = row.get("_rail_feed") or ""
                        el = row.get("_rail_elem") or ""
                        if b[0] == R:
                            seen_rail.add(R)
                            continue
                        if (R in seen_rail and el and el != feed
                                and b[0] == el):
                            return True
                    return False
                ends = [e for e in ends if not _rail_violation(e[1])]
            def _batt_end(ed, path):
                row = path[-1][2] if path else None
                return (isinstance(row, dict)
                        and bool(row.get("_batt_pin")))

            _miss_gnd = not any(
                _ground_end(ed, p) for (ed, _ep), p in ends)
            _miss_batt = not any(
                _batt_end(ed, p) for (ed, _ep), p in ends)
            if _hit_cap and (_miss_gnd or _miss_batt):
                # sieci z rozgałęźnikami (U31 łączy ~40 odbiorników masy,
                # SP1052 ~30 odbiorników EJECT): punkty masy i bieguny
                # baterii leżą za limitem pierwszego przebiegu
                deep = _wire_net_paths(adj, node, banned=pin_ban,
                                       max_nodes=4000, max_ends=600,
                                       pass_fn=pfn)
                if rail_nodes:
                    deep = [e for e in deep if not _rail_violation(e[1])]
                if (any(_ground_end(ed, p) for (ed, _ep), p in deep)
                        or any(_batt_end(ed, p) for (ed, _ep), p in deep)):
                    ends = deep
            # tor nie może wracać przez własną krawędź elementu (RT64 ->
            # [fuse F18] -> RT5 przy pytaniu o F18): końce po drugiej stronie
            # zapytanego elementu należą do drugiego pinu, nie do tego
            ends = [e for e in ends
                    if not any(
                        isinstance(_row, dict)
                        and ((_row.get("_fuse_dev") or "") == ndev
                             or ((_row.get("_fuse_clean") or "")
                                 and (_row.get("_fuse_clean") or "") == clean))
                        and _a[0] != ndev and _b[0] != ndev
                        for _a, _b, _row in e[1])]
            if rail_members:
                # członkowie szyny jako odnogi 'fuse' — klik w odnogę
                # otwiera obwód sąsiedniego bezpiecznika (jak przy
                # szynach-zworach 'bars'); ich własny tor jest przycięty
                # regułą _rail_violation, więc dokładamy go syntetycznie
                sib_seen = set()
                for (ed, ep), path in list(ends):
                    for hi, (a, b, row) in enumerate(path):
                        if not (isinstance(row, dict) and row.get("_rail_rail")
                                and b[0] == row["_rail_rail"]):
                            continue
                        rnode = b
                        for mel, feed_nd in (rail_members.get(rnode[0])
                                             or {}).items():
                            if (rnode[0], mel) in sib_seen:
                                continue
                            en = (mel, "")
                            # element już leży na ścieżce (tor przechodzi
                            # przez niego jak przez aparat) — odnoga to
                            # ścieżka ucięta na jego pierwszym wystąpieniu
                            _ei = next(
                                (i for i, (_a, _b, _r)
                                 in enumerate(path[:hi + 1])
                                 if _b == en), None)
                            if _ei is not None:
                                sib_seen.add((rnode[0], mel))
                                ends.append((en, path[:_ei + 1]))
                                continue
                            extra = []
                            if feed_nd != en:
                                # tor szyna→kołek slotu→element — odnoga
                                # pokazuje, przez którą szpilkę wisi
                                rb = adj.get(rnode, {}).get(feed_nd)
                                rf = adj.get(feed_nd, {}).get(en)
                                if isinstance(rb, dict) and isinstance(rf, dict):
                                    # kołek elementu może już leżeć na
                                    # ścieżce (wejście na hub szyny przez
                                    # tę samą szpilkę) — skracamy tor
                                    # zamiast rysować pętlę
                                    # kołek→SZYNA→kołek→element
                                    _cut = next(
                                        (i for i, (_a, _b, _r)
                                         in enumerate(path[:hi + 1])
                                         if _a == feed_nd or _b == feed_nd),
                                        None)
                                    if _cut is not None:
                                        # ścieżka ma kończyć się NA
                                        # kołku: gdy jest 'a' ogniwa,
                                        # odcinamy przed nim
                                        _pre = (path[:_cut + 1]
                                                if path[_cut][1] == feed_nd
                                                else path[:_cut])
                                        ends.append(
                                            (en, _pre
                                             + [(feed_nd, en, rf)]))
                                        sib_seen.add((rnode[0], mel))
                                        continue
                                    extra = [(rnode, feed_nd, rb),
                                             (feed_nd, en, rf)]
                            if not extra:
                                er = adj.get(en, {}).get(rnode)
                                if not isinstance(er, dict):
                                    er = next(
                                        (rr for rr
                                         in adj.get(en, {}).values()
                                         if isinstance(rr, dict)
                                         and rr.get("_rail_rail") == rnode[0]),
                                        None)
                                if er is None:
                                    continue
                                extra = [(rnode, en, er)]
                            sib_seen.add((rnode[0], mel))
                            ends.append((en, path[:hi + 1] + extra))
            seen_e = set()
            ends_out = []
            roles = set()
            for (ed, ep), path in ends:
                if (ed, ep) == node or (ed, ep) in seen_e:
                    continue
                seen_e.add((ed, ep))
                last_row = path[-1][2] if path else None
                role = _circuit_end_role(ed, last_row, dev_funcs, bom_names)
                # strzałka NA aparat (zasilanie/wejście modułu) unieważnia
                # rozpoznanie źródła po słowach kluczowych: pin wprowadza
                # zasilanie DO modułu, więc moduł jest tu współodbiornikiem
                eclean0 = clean_device_code(ed) or ed
                adir = arrow_dirs.get((eclean0.upper(), str(ep)))
                if adir == "in" and role == "source":
                    role = "load"
                roles.add(role)
                hops = [_wire_hop(a[0], a[1], b[0], b[1], row)
                        for (a, b, row) in path]
                for h, (a, b, _row) in zip(hops, path):
                    # funkcja i liczba przewodów w węźle pośrednim — łączenia
                    # (Splice) zbierające wiele przewodów widać na diagramie
                    h["to_function"] = (dev_funcs.get(b[0]) or dev_funcs.get(h["to_clean"])
                                        or bom_names.get(h["to_clean"]) or "")
                    h["to_degree"] = len(adj.get(b, {}))
                eclean = clean_device_code(ed) or ed
                ends_out.append({
                    "device": ed, "pin": ep, "clean": eclean, "role": role,
                    "arrow": adir or "",
                    "cust": _is_cust_splice(ed),
                    "function": dev_funcs.get(ed) or dev_funcs.get(eclean)
                                or bom_names.get(eclean) or "",
                    "desc": explain_device_code(ed, glossary, lang=lang) or "",
                    "path": hops,
                    "via_fuse": any(h.get("internal") == "fuse" for h in hops),
                    "via_relay": any(h.get("internal") == "relay" for h in hops),
                    "via_stud": (any(_is_stud_hop(h) for h in hops)
                                 or eclean in block_cleans),
                    "batt_name": next((h.get("batt_name") for h in hops
                                       if h.get("internal") == "battery"
                                       and h.get("batt_name")), ""),
                    "batt": ("+" if any(h.get("internal") == "battery"
                                        and h.get("batt_pin") == "+"
                                        for h in hops)
                             else "-" if any(h.get("internal") == "battery"
                                             and h.get("batt_pin") == "-"
                                             for h in hops) else ""),
                    "shared": (max(0, len(adj.get((ed, ep), {})) - 1)
                               if role == "gnd" else 0),
                })
                ends_out[-1]["cls"] = _end_cls(ends_out[-1])
            if not ends_out:
                continue
            all_ends = ends_out
            first = ends_out[0]["path"][0] if ends_out[0]["path"] else {}
            gnd_net = "gnd" in roles or bool(_GROUND_POINT_FUNC_RE.search(
                f'{first.get("signal") or ""} {first.get("signal_name") or ""}'))
            if gnd_net:
                role = "gnd"
                # właściwe punkty masy (zaciski RT 'GND BSI', '+GND') mają
                # pierwszeństwo przed minusami innych odbiorników ('Fluid Warmer -')
                strong = [e for e in ends_out if _is_ground_point(e)]
                if strong:
                    ends_out = strong
                else:
                    # brak rozpoznanego punktu masy: na łączeniach idziemy
                    # najgrubszym przewodem — ten biegnie do punktu masowego
                    thick = _thickest_wire_end(adj, node, pass_fn)
                    ends_out = [e for e in ends_out if e["role"] == "gnd"]
                    if thick:
                        (ed, ep), path = thick
                        ends_out = [e for e in ends_out if (e["device"], e["pin"]) != (ed, ep)]
                        hops = [_wire_hop(a[0], a[1], b[0], b[1], row) for (a, b, row) in path]
                        for h, (a, b, _row) in zip(hops, path):
                            h["to_function"] = (dev_funcs.get(b[0]) or dev_funcs.get(h["to_clean"])
                                                or bom_names.get(h["to_clean"]) or "")
                            h["to_degree"] = len(adj.get(b, {}))
                        eclean = clean_device_code(ed) or ed
                        ends_out.insert(0, {
                            "device": ed, "pin": ep, "clean": eclean, "role": "gnd",
                            "cust": _is_cust_splice(ed),
                            "function": dev_funcs.get(ed) or dev_funcs.get(eclean)
                                        or bom_names.get(eclean) or "",
                            "desc": explain_device_code(ed, glossary, lang=lang) or "",
                            "path": hops, "via_fuse": False, "via_relay": False,
                            "shared": max(0, len(adj.get((ed, ep), {})) - 1),
                            "thickest": True,
                        })
                    if not ends_out:
                        role, ends_out = "other", all_ends
                if strong:
                    # główna ścieżka: ta wzdłuż najgrubszego przewodu, potem
                    # najgrubsze przewody za pierwszym łączeniem
                    thick = _thickest_wire_end(adj, node, pass_fn)
                    t_end = thick[0] if thick else None
                    ends_out.sort(key=lambda e: ((e["device"], e["pin"]) != t_end,
                                                 -_path_min_cross_section(e["path"][1:] or e["path"]),
                                                 len(e["path"]), _natural_sort_key(e["clean"])))
            elif roles & {"source", "terminal", "fuse", "relay"}:
                role = "feed"
            else:
                role = "other"
            if role != "gnd":
                # ścieżka główna pierwsza: końce dochodzące do bieguna
                # akumulatora (+ przed −), potem szpilki/zaciski, przekaźniki,
                # elementy bezpiecznikowe i dopiero odbiorniki. Dla torów
                # +→+ (mostkowanie baterii przez przekaźnik) obie strony z
                # batt='+' wyszukują się na górze karty.
                def _end_rank(e):
                    if e.get("batt") == "+" or e.get("via_stud"):
                        r = 0
                    elif e["role"] in ("source", "terminal"):
                        r = 1
                    elif e["role"] == "fuse":
                        r = 2
                    elif e["role"] == "relay":
                        r = 3
                    elif e.get("batt") == "-" or e["role"] == "gnd":
                        r = 4
                    else:
                        r = 5
                    return (r, len(e["path"]),
                            _natural_sort_key(e["clean"]))
                ends_out.sort(key=_end_rank)
            pins_out.append({"pin": npin, "role": role, "ends": ends_out})
        if pins_out:
            loads_out.append({
                "device": ndev, "clean": clean,
                "function": dev_funcs.get(ndev) or dev_funcs.get(clean)
                            or bom_names.get(clean) or "",
                "desc": explain_device_code(ndev, glossary, lang=lang) or "",
                "pins": pins_out,
            })

    # Bezpiecznik przez terminale -RT przy przezroczystej oprawce: scal
    # obciążenia terminali w jeden syntetyczny węzeł elementu -F — symbol
    # bezpiecznika rysuje się między stroną zasilania a stroną odbiornika
    # (F9: 444 -> F9:1 -> [topik] -> F9:2 -> 159A_2 -> RT21 -> A10:15A).
    if (fuse_term_devs and fuse_rows and loads_out
            and all(ld["device"] in fuse_term_devs for ld in loads_out)):
        tloads = {ld["device"]: ld for ld in loads_out}
        fdev = next(((fr["device_code"] or "").strip()
                     for fr in fuse_rows
                     if (fr["device_code"] or "").strip()), "")
        fclean = dev_q or clean_device_code(fdev) or fdev

        def _term_feed(ld):
            # strona zasilania: terminal, którego sieć kończy się na
            # punkcie zasilania/studzie ('terminal' jak RT169/RT59)
            return any(e["role"] == "terminal"
                       for p in ld["pins"] for e in p["ends"])
        ordered_t = [d for d in fuse_term_devs if d in tloads]
        # szyny-zwory narzucają pin stroną geometrii schematu — na
        # planszach Walii etykieta terminala POD symbolem -F to pin 1
        # (F9:1=RT167 zwora), NAD symbolem = pin 2 (F10:2=F41:2 przez
        # RT134, szyna BSI na pinach 2). Odczepy szyny nie dostają
        # osobnych pinów — scalają się w pin zwory.
        pin_no = {}
        tap_skip = set()
        for kd, bar in fuse_bars.items():
            if kd not in ordered_t:
                continue
            pn = bar.get("pin") or {"dn": "1", "up": "2"}.get(
                bar.get("side"), "")
            if not pn:
                continue
            pin_no[kd] = pn
            for t in bar.get("taps") or ():
                if t != kd:
                    tap_skip.add(t)
                    pin_no.setdefault(t, pn)
        rest = [d for d in ordered_t if d not in pin_no]
        feeds = [d for d in rest if _term_feed(tloads[d])]
        outs = [d for d in rest if not _term_feed(tloads[d])]
        if pin_no:
            free = [str(i) for i in range(1, 20)
                    if str(i) not in set(pin_no.values())]
            for i, d in enumerate(feeds + outs):
                pin_no[d] = free[i]
        elif len(feeds) == 1 and len(outs) == len(ordered_t) - 1:
            pin_no = {feeds[0]: "1"}
            pin_no.update({d: str(i + 2) for i, d in enumerate(outs)})
        elif len(ordered_t) == 1:
            pin_no = {ordered_t[0]: "1" if feeds else "2"}
        else:
            pin_no = {d: str(i + 1) for i, d in enumerate(ordered_t)}
        def _own_fuse_cross(path):
            # koniec osiągnięty przez własną krawędź zapytanego elementu
            # (terminal A -> [fuse F18] -> terminal B) należy do drugiej
            # strony bezpiecznika — tu dublowałby końce obu pinów
            return any(
                h.get("internal") == "fuse"
                and (h.get("internal_label") or "").split()
                and (h.get("internal_label") or "").split()[0] == fclean
                and h.get("from") != fdev and h.get("to") != fdev
                for h in path)

        pins_syn = []
        for d in sorted(ordered_t,
                        key=lambda d: _natural_sort_key(pin_no.get(d) or "1")):
            if d in tap_skip:
                continue
            fpn = pin_no.get(d) or "1"
            # terminal zwory: tor pin->odczepy prowadzimy przez syntetyczny
            # węzeł szyny (rysowany prostokątem), a pozostałe bezpieczniki
            # szyny dołączamy jako odnogi na tym węźle — klik otwiera ich
            # własne obwody (F9:1 —[ZW]— F11:1, RT167 to odczep szyny)
            bar = fuse_bars.get(d)
            ends2 = []
            if bar:
                bdev = bar.get("node") or ""
                lbl = bar.get("label") or ""
                bh = bar.get("holder") or ""
                h_pin = _wire_hop(fdev, fpn, bdev, "",
                                  {"_internal": "stub",
                                   "_bar_holder": bh,
                                   "patch_id": bar.get("patch_id") or 0})
                for tap in bar.get("taps") or ():
                    tl = tloads.get(tap)
                    if not tl:
                        continue
                    for p in tl["pins"]:
                        h_bar = _wire_hop(
                            bdev, "", tap, p["pin"],
                            {"_internal": "busbar",
                             "_internal_label": lbl,
                             "_bar_holder": bh,
                             "patch_id": bar.get("patch_id") or 0})
                        for e in p["ends"]:
                            if _own_fuse_cross(e.get("path") or []):
                                continue
                            e2 = dict(e)
                            e2["path"] = [h_pin, h_bar] \
                                + list(e["path"] or [])
                            ends2.append(e2)
                for sib_dev, sib_pin in bar.get("sibs") or ():
                    sib_clean = clean_device_code(sib_dev) or sib_dev
                    ends2.append({
                        "device": sib_dev, "pin": sib_pin,
                        "clean": sib_clean,
                        "role": "fuse",
                        "function": "", "desc": "",
                        "path": [h_pin,
                                 _wire_hop(bdev, "", sib_dev,
                                           sib_pin,
                                           {"_internal": "busbar",
                                            "_internal_label": lbl,
                                            "_bar_holder": bh,
                                            "patch_id": bar.get("patch_id") or 0})],
                        "via_fuse": False, "via_relay": False,
                        "shared": 0})
            else:
                for p in tloads[d]["pins"]:
                    pref_path = [_wire_hop(
                        fdev, fpn, d, p["pin"],
                        {"_internal": "stub",
                         "_internal_label": "przylącze"})]
                    for e in p["ends"]:
                        if _own_fuse_cross(e.get("path") or []):
                            continue
                        e2 = dict(e)
                        e2["path"] = pref_path + list(e["path"] or [])
                        ends2.append(e2)
            if ends2:
                # strona z samymi odbiornikami (np. F18:2 -> RT17 winda)
                # to nie 'feed' — tylko strona z kotwicą (biegun/stud/
                # źródło) jest zasilaniem
                _prole = ("gnd" if all(
                    e.get("role") == "gnd" or e.get("batt") == "-"
                    for e in ends2)
                    else "feed" if any(
                        e.get("batt") or e.get("via_stud")
                        or e.get("role") in ("source", "terminal", "fuse",
                                             "relay", "gnd")
                        for e in ends2)
                    else "other")
                pins_syn.append({"pin": fpn, "role": _prole,
                                 "ends": ends2})
        if pins_syn:
            first_idx = min(i for i, ld in enumerate(loads_out)
                            if ld["device"] in tloads)
            loads_out = [ld for ld in loads_out
                         if ld["device"] not in tloads]
            loads_out.insert(first_idx, {
                "device": fdev,
                "clean": fclean,
                "function": (dev_funcs.get(fdev) or dev_funcs.get(fclean)
                             or bom_names.get(fclean) or ""),
                "desc": explain_device_code(fdev, glossary, lang=lang) or "",
                "pins": pins_syn,
            })

    # Jednopinowy element -F na rozszczepionym slocie -U (u_split):
    # raport scala go w pin '', ale ścieżki wychodzą przez dwa kołki
    # slotu (U9:1/U9:2). Rozdziel końce wg kołka pierwszego przeskoku
    # 'fuse', żeby diagram pokazał dwie strony jak przy F49.
    for ld in loads_out:
        if len(ld.get("pins") or []) != 1 or ld["pins"][0].get("pin") != "":
            continue
        ends0 = ld["pins"][0].get("ends") or []
        by_slot_pin = {}
        ok = bool(ends0)
        for e in ends0:
            h0 = (e.get("path") or [None])[0]
            if (not h0 or h0.get("internal") != "fuse"
                    or h0.get("to") == ld["device"]):
                ok = False
                break
            by_slot_pin.setdefault(h0.get("to_pin") or "", []).append(e)
        if ok and len([k for k in by_slot_pin if k]) > 1:
            ld["pins"] = [{"pin": sp, "role": "feed", "ends": by_slot_pin[sp]}
                          for sp in sorted(by_slot_pin,
                                           key=_natural_sort_key)]

    # ── 2b. Obwody cewek przekaźników napotkanych na ścieżkach ──────
    # Gdy tor przechodzi przez styk przekaźnika, cewka to osobny obwód
    # sterowania (np. 85/86, złącze X185 dla styczników WM V231) —
    # dołączamy jej przebieg, żeby można było sprawdzić też sterowanie.
    def _coil_pass(nd):
        """Jak tor główny, ale zatrzymuje się na zacisku masy — inaczej
        końcem cewki jest cała gwiazda GND za punktem masowym."""
        if not pass_fn(nd):
            return False
        ec = clean_device_code(nd[0]) or nd[0]
        return not _is_ground_point({
            "device": nd[0], "clean": ec,
            "function": (dev_funcs.get(nd[0]) or dev_funcs.get(ec)
                         or bom_names.get(ec) or "")})

    def _mk_end(ed, ep, path, prefix=None, **extra):
        """Koniec ścieżki w formacie odpowiedzi; prefix — przeskoki przed
        ścieżką BFS (np. wewnętrzny styk 30->87 w widoku przekaźnika)."""
        last = path[-1][2] if path else None
        hops = [_wire_hop(a[0], a[1], b[0], b[1], row)
                for (a, b, row) in list(prefix or []) + list(path)]
        for h, (_a, b, _row) in zip(hops, list(prefix or []) + list(path)):
            h["to_function"] = (dev_funcs.get(b[0]) or dev_funcs.get(h["to_clean"])
                                or bom_names.get(h["to_clean"]) or "")
            h["to_degree"] = len(adj.get(b, {}))
        eclean = clean_device_code(ed) or ed
        out = {
            "device": ed, "pin": ep, "clean": eclean,
            "role": _circuit_end_role(ed, last, dev_funcs, bom_names),
            "cust": _is_cust_splice(ed),
            "function": (dev_funcs.get(ed) or dev_funcs.get(eclean)
                         or bom_names.get(eclean) or ""),
            "desc": explain_device_code(ed, glossary, lang=lang) or "",
            "path": hops,
            "via_fuse": any(h.get("internal") == "fuse" for h in hops),
            "via_relay": any(h.get("internal") == "relay" for h in hops),
            "via_stud": (any(_is_stud_hop(h) for h in hops)
                         or eclean in block_cleans),
            "batt_name": next((h.get("batt_name") for h in hops
                               if h.get("internal") == "battery"
                               and h.get("batt_name")), ""),
            "batt": ("+" if any(h.get("internal") == "battery"
                                and h.get("batt_pin") == "+" for h in hops)
                     else "-" if any(h.get("internal") == "battery"
                                     and h.get("batt_pin") == "-" for h in hops)
                     else ""),
        }
        out.update(extra)
        # klasa końca do grupowania odnóg na diagramie: feed (zasilanie),
        # ground (masa), load (odbiornik), coil (sterowanie cewką),
        # branch (bezpiecznik/przekaźnik/inne odgałęzienie)
        out["cls"] = _end_cls(out)
        return out

    def _extend_fuse_end(e):
        """Koniec typu bezpiecznik/oprawka: przechodzi przez element na
        drugą stronę (przez szynę, wejściowy bezpiecznik banku, zaciski)
        aż do bieguna baterii. Zwraca scalony koniec (ścieżka = dotychczasowa
        + przedłużenie, ext=True) albo None, gdy za bezpiecznikiem nie ma
        baterii. Dzięki temu tor głównego obwodu bezpiecznika i cewki
        dochodzi do plusa, a nie kończy się na sąsiednim bezpieczniku."""
        if e.get("role") != "fuse" or not e.get("path"):
            return None
        start = (e["device"], e["pin"])
        if start not in adj:
            return None
        banned = set()
        for h in e["path"]:
            banned.add((h["from"], h["from_pin"]))
            banned.add((h["to"], h["to_pin"]))
        banned.discard(start)
        best = None
        for (ed, ep), raw in _wire_net_paths(adj, start, banned=banned,
                                             max_nodes=900, max_ends=80,
                                             pass_fn=pass_fn):
            if ed == e["device"]:
                continue
            ne = _mk_end(ed, ep, raw)
            if ne["batt"] != "+" and not ne["via_stud"]:
                continue
            if best is None or (ne["batt"] != "+", len(raw)) < \
                    (best["batt"] != "+", len(best["path"])):
                best = ne
        if best is None:
            return None
        best["path"] = list(e["path"]) + best["path"]
        best["via_fuse"] = True
        best["via_relay"] = any(h.get("internal") == "relay"
                                for h in best["path"])
        best["ext"] = True
        for k, v in e.items():
            if k in ("coil_pin", "coil_pin_name", "coil_dev"):
                best[k] = v
        best["cls"] = _end_cls(best)
        return best

    def _relay_label(rd):
        info = relay_coils.get(rd) or {}
        return info.get("clean") or clean_device_code(rd) or rd

    def _relay_func(rd):
        rc = _relay_label(rd)
        return ((relay_coils.get(rd) or {}).get("function")
                or dev_funcs.get(rd) or dev_funcs.get(rc) or bom_names.get(rc) or "")

    def _coil_rc(rd):
        info = relay_coils.get(rd)
        if not info or not info.get("coil_nodes"):
            return None
        coil_set = set(info["coil_nodes"])
        coil_ends, seen_ce = [], set()
        for cnd in info["coil_nodes"]:
            if cnd not in adj:
                continue
            for (ced, cep), cpath in _wire_net_paths(
                    adj, cnd, banned=coil_set - {cnd},
                    max_nodes=800, max_ends=40, pass_fn=_coil_pass):
                if (ced, cep) in coil_set or (ced, cep) in seen_ce:
                    continue
                seen_ce.add((ced, cep))
                coil_ends.append(_mk_end(ced, cep, cpath, coil_pin=cnd[1],
                                         coil_pin_name=(info.get("coil_names") or {}).get(cnd[1]) or cnd[1],
                                         coil_dev=clean_device_code(cnd[0]) or cnd[0]))
        # końce typu bezpiecznik/oprawka: przechodzimy przez element do
        # bieguna baterii (plus obwodu sterowania), zamiast kończyć na nim
        _ext_done = 0
        for _i, _ce in enumerate(coil_ends):
            if _ce["role"] == "fuse" and _ext_done < 6:
                _ext_done += 1
                _ne = _extend_fuse_end(_ce)
                if _ne:
                    coil_ends[_i] = _ne
        # tor przez własne styki tej cewki (samopodtrzymanie / pętla przez
        # styk roboczy) nie jest obwodem cewki — pokazałby tor styków
        _own = {cnd[0] for cnd in coil_set} | {rd}
        coil_ends = [x for x in coil_ends if not any(
            h.get("internal") == "relay" and h.get("relay_dev") in _own
            for h in x["path"])] or coil_ends
        # sieć masy: jeśli pin cewki wychodzi przez przewód masowy
        # (sygnał pierwszego przeskoku: 'GND BIR Relay' 999_135) albo
        # wśród jego końców jest punkt masy — cała ta strona to masa,
        # nie obwód sterowania (końce za splice'em masy X25:2/X40:2/
        # X61a:3 są minusem modułów, nie odbiornikami cewki)
        _by_pin = {}
        for _ce in coil_ends:
            _by_pin.setdefault(_ce.get("coil_pin") or "", []).append(_ce)
        for _ces in _by_pin.values():
            _first = (_ces[0].get("path") or [{}])[0]
            _gnd_net = any(e["role"] == "gnd" or e.get("batt") == "-"
                           for e in _ces) or bool(_GROUND_POINT_FUNC_RE.search(
                f'{_first.get("signal") or ""} {_first.get("signal_name") or ""}'))
            if not _gnd_net:
                continue
            for e in _ces:
                e["role"] = "gnd"
                e["cls"] = _end_cls(e)
        # najpierw masa, potem bateria +, potem zasilanie sterowania
        def _coil_rk(x):
            if x["role"] == "gnd":
                return 0
            if x.get("batt") == "+":
                return 1
            return {"source": 2, "terminal": 2, "load": 3}.get(x["role"], 4)
        coil_ends.sort(key=lambda x: (_coil_rk(x), len(x["path"]),
                                      _natural_sort_key(x["clean"])))
        if not coil_ends:
            return None
        # limit per pin cewki (masa / sterowanie to osobne strony —
        # liczna sieć masy nie może wypchnąć końców drugiego pinu)
        _per_pin = {}
        for _ce in coil_ends:
            _per_pin.setdefault(_ce.get("coil_pin") or "", []).append(_ce)
        coil_ends = [_ce for _ces in _per_pin.values()
                     for _ce in _ces[:6]]
        return {"device": rd, "clean": _relay_label(rd),
                "function": _relay_func(rd),
                "coil_label": info.get("coil_label") or "",
                "suppression": info.get("suppression") or "",
                "timed": bool(info.get("timed")),
                "ends": coil_ends}

    def _coils_cascade(rds, limit=6):
        """Obwody cewek + cewki przekaźników, przez których styki idzie
        zasilanie/masa tych cewek (X241:86 <- styk 87 X242 -> cewka X242)."""
        out, seen = [], set()
        queue = [(rd, "") for rd in rds]
        while queue and len(out) < limit:
            rd, via = queue.pop(0)
            if rd in seen:
                continue
            seen.add(rd)
            rc = _coil_rc(rd)
            if not rc:
                continue
            if via:
                rc["drives"] = via
            out.append(rc)
            for e in rc["ends"]:
                for h in e["path"]:
                    nrd = h.get("relay_dev") or ""
                    if nrd and nrd not in seen:
                        queue.append((nrd, rc["clean"]))
        return out

    for ld in loads_out:
        # cewka tylko dla przekaźników na RYSOWANYM torze — diagram bierze
        # pierwszy pin 'feed' i pierwszy 'gnd'; inne piny odbiornika mogą
        # biec przez obce przekaźniki (np. X300':14 przez K8) i mieszać
        feed_p = next((p for p in ld["pins"] if p["role"] == "feed"), None) \
            or next((p for p in ld["pins"] if p["role"] != "gnd"), None)
        gnd_p = next((p for p in ld["pins"] if p["role"] == "gnd"), None)
        # widok bezpiecznika: strona odbiornika ląduje na pinie 'other' —
        # skanuj wszystkie piny, żeby dołączyć cewkę przekaźnika obwodu
        scan_pins = (ld["pins"] if _CIRCUIT_FUSE_RE.match(ld["clean"] or "")
                     else (feed_p, gnd_p))
        seen_rd = []
        for p in scan_pins:
            if not p:
                continue
            for e in p["ends"]:
                for h in e["path"]:
                    rd = h.get("relay_dev") or ""
                    if rd and rd not in seen_rd:
                        seen_rd.append(rd)
        rcs = _coils_cascade(seen_rd)
        if rcs:
            ld["relay_coils"] = rcs

    # ── 2c. Widok przekaźnika: obwody przełączane 30->87 / 30->87a ──
    # Przewód/gniazdo bez odbiornika na końcu, a na styku przekaźnika:
    # od styku wspólnego (30) tor zasilania w górę, od każdego styku
    # roboczego (87 NO, 87a NC) tor w dół do odbiornika, pod spodem
    # obwód cewki (85/86) z kaskadą przekaźników sterujących cewką.
    def _relay_view(rd):
        edges = relay_edges.get(rd) or []
        if not edges:
            return None
        names = {}
        for a, b, row in edges:
            pn = row.get("_pin_names") or {}
            for nd in (a, b):
                names.setdefault(nd, str(pn.get(f"{nd[0]}|{nd[1]}") or nd[1]))
        contacts = set(names)

        def _trace(nd):
            out, seen = [], set()
            for (ed, ep), path in _wire_net_paths(
                    adj, nd, banned=contacts - {nd}, max_nodes=800,
                    max_ends=24, pass_fn=pass_fn):
                if (ed, ep) == nd or (ed, ep) in seen or (ed, ep) in contacts:
                    continue
                seen.add((ed, ep))
                out.append(((ed, ep), path))
            return out

        common = next((nd for nd, nm in names.items() if nm.upper() == "30"), None)
        if common is None:
            deg = {}
            for a, b, _r in edges:
                for nd in (a, b):
                    deg[nd] = deg.get(nd, 0) + 1
            multi = [nd for nd, c in deg.items() if c > 1]
            if len(multi) == 1:
                common = multi[0]
        traced = {nd: _trace(nd) for nd in contacts}
        if common is None:
            # para styków bez numeracji (5/5b, styk główny stycznika):
            # stroną zasilania jest ta z bezpiecznikiem/źródłem
            def _supply_score(nd):
                roles = {_circuit_end_role(ed, p[-1][2] if p else None,
                                           dev_funcs, bom_names)
                         for (ed, _ep), p in traced[nd]}
                return (0 if roles & {"fuse", "source", "terminal"} else 1,
                        _natural_sort_key(names[nd]))
            common = sorted(contacts, key=_supply_score)[0]

        c_name = names[common]
        pins = [{"pin": common[1], "node_dev": common[0], "relay_pin": c_name,
                 "role": "feed",
                 "ends": [_mk_end(ed, ep, path) for (ed, ep), path in traced[common]]}]
        others = sorted((nd for nd in contacts if nd != common),
                        key=lambda nd: _natural_sort_key(names[nd]))
        for nd in others:
            row = (adj.get(common) or {}).get(nd)
            if row is None:
                continue
            nm = names[nd]
            pins.append({
                "pin": nd[1], "node_dev": nd[0], "relay_pin": nm,
                "role": "switched",
                "contact": "NC" if nm.upper() == "87A" else
                           "NO" if nm.upper() == "87" else "",
                "ends": [_mk_end(ed, ep, path, prefix=[(common, nd, row)])
                         for (ed, ep), path in traced[nd]],
            })
        if len(pins) < 2 and not pins[0]["ends"]:
            return None
        cdev = common[0]
        cclean = clean_device_code(cdev) or cdev
        rlabel = _relay_label(rd)
        return {
            "device": cdev, "clean": cclean,
            "function": _relay_func(rd) or dev_funcs.get(cdev)
                        or dev_funcs.get(cclean) or bom_names.get(cclean) or "",
            "desc": explain_device_code(cdev, glossary, lang=lang) or "",
            "relay_view": {"relay_dev": rd, "relay_clean": rlabel,
                           "socket": cclean if cclean != rlabel else "",
                           "common_pin": c_name},
            "pins": pins,
            "relay_coils": _coils_cascade([rd]),
        }

    for rd in relay_view_devs[:4]:
        rv = _relay_view(rd)
        if rv is None and (relay_coils.get(rd) or {}).get("coil_nodes"):
            # przekaźnik bez rozpoznanych styków — przynajmniej cewka
            cdev = relay_coils[rd]["coil_nodes"][0][0]
            cclean = clean_device_code(cdev) or cdev
            rv = {"device": cdev, "clean": cclean, "function": _relay_func(rd),
                  "desc": "", "pins": [],
                  "relay_view": {"relay_dev": rd, "relay_clean": _relay_label(rd),
                                 "socket": "", "common_pin": ""},
                  "relay_coils": _coils_cascade([rd])}
        if rv and (rv["pins"] or rv["relay_coils"]):
            loads_out.append(rv)

    # ── 3. Etykiety modułów sterownika dla końców-źródeł ─────────
    # A103/A104/A105 -> "Carnation 1/2/3 · O<n.m>", CP20-Ox -> "Acetech · O.n"
    # X396/X397 z funkcją "ACETECH OXP3 #3 ..." -> źródło zasilania.
    _ctype, cname, ctrl_parsed = _controller_parsed(ps_code)

    # Zasilanie samego modułu sterownika: złącze modułu (X4 'Switch Node')
    # to tylko wyjścia — grubo-przewodowe zasilanie doprowadza osobny
    # zacisk oczkowy -RT przy module (RT14), spięty przewodem z zaciskiem
    # bezpiecznika (RT36). Ścieżka: kandydaci -RT w lokalizacji złącza
    # ze zgodną funkcją -> przejście grafem przez elementy przechodnie
    # -> zacisk należący do bezpiecznika z geometrii schematu (rails).
    # Fallback: zgodność nazwy obwodu bezpiecznika (circuits) z funkcją
    # złącza — oznaczana match='circuits', bo to powiązanie po nazwach.
    _msup_cache = {}

    def _fnorm(s):
        return re.sub(r"\s+", " ", (s or "").upper()).strip()

    def _module_supply(func_text, conn_dev):
        fn = _fnorm(func_text)
        if not fn:
            return None
        loc = (conn_dev or "").rsplit("-", 1)[0] if "-" in (conn_dev or "") else ""
        cache_key = (fn, loc)
        if cache_key in _msup_cache:
            return _msup_cache[cache_key]
        out = None
        msconn = None
        try:
            msconn = get_db()
            mscur = msconn.cursor()
            if loc and adj:
                # kandydaci: zaciski -RT w lokalizacji modułu o zgodnej funkcji
                cands = []
                for (ndev, _np) in adj.keys():
                    if not ndev or not ndev.startswith(loc + "-"):
                        continue
                    cl = clean_device_code(ndev) or ""
                    if not _CIRCUIT_RT_RE.match(cl):
                        continue
                    rfn = _fnorm(dev_funcs.get(ndev) or dev_funcs.get(cl)
                                 or bom_names.get(cl) or "")
                    if rfn and (rfn == fn or fn in rfn or rfn in fn):
                        cands.append(ndev)
                if cands:
                    # indeks zacisków/slotów bezpiecznikowych z geometrii
                    _rl = _ps_fuse_rails(mscur, conn_ids, ps_code, adj)
                    term2fuse = {}
                    for _fc, _ts in ((_rl or {}).get("terms") or {}).items():
                        for _td in _ts or ():
                            term2fuse.setdefault(_td, _fc)
                    for _fc, _ss in ((_rl or {}).get("slots") or {}).items():
                        for _td in _ss or ():
                            term2fuse.setdefault(_td, _fc)
                    if term2fuse:
                        # BFS na poziomie urządzeń przez elementy przechodnie
                        from collections import deque
                        start = cands[0]
                        prev = {start: (None, "")}
                        hit_dev, hit_fuse = None, ""
                        dq = deque([start])
                        while dq and not hit_dev and len(prev) < 400:
                            cur_dev = dq.popleft()
                            depth = 0
                            _d = cur_dev
                            while prev.get(_d) and prev[_d][0] is not None:
                                depth += 1
                                _d = prev[_d][0]
                            if depth > 6:
                                continue
                            neigh = set()
                            for (ndev, _np), nbrs in adj.items():
                                if ndev != cur_dev:
                                    continue
                                for (tdev, _tp), row in nbrs.items():
                                    if isinstance(row, dict) and row.get("_internal") not in (
                                            "", None):
                                        # krawędzie wewnętrzne aparatów nie
                                        # przenoszą zasilania modułu — poza
                                        # zworami/szpilkami (stud to ten sam węzeł)
                                        if row.get("_internal") not in ("stud", "mate"):
                                            continue
                                    neigh.add((tdev, row))
                            for tdev, row in sorted(neigh):
                                if not tdev or tdev in prev:
                                    continue
                                tcl = clean_device_code(tdev) or ""
                                if not _CIRCUIT_PASS_RE.match(tcl) \
                                        and not _CIRCUIT_RT_RE.match(tcl):
                                    continue
                                sig = ""
                                try:
                                    sig = row["signal"] or ""
                                except Exception:
                                    sig = ""
                                prev[tdev] = (cur_dev, sig)
                                if tdev in term2fuse:
                                    hit_dev, hit_fuse = tdev, term2fuse[tdev]
                                    break
                                dq.append(tdev)
                        if hit_dev:
                            chain = []
                            _d = hit_dev
                            while _d is not None:
                                chain.append(clean_device_code(_d) or _d)
                                _p = prev.get(_d)
                                _d = _p[0] if _p else None
                            chain.reverse()
                            wires = []
                            _d = hit_dev
                            while prev.get(_d) and prev[_d][0] is not None:
                                if prev[_d][1]:
                                    wires.append(prev[_d][1])
                                _d = prev[_d][0]
                            wires.reverse()
                            rating, holder, fuse_dev = "", "", ""
                            try:
                                fr = mscur.execute(
                                    "SELECT device_code, rating, holder_code"
                                    "  FROM zuken_ps_fuses"
                                    "  WHERE ps_code = ? AND device_clean = ?"
                                    "  ORDER BY id LIMIT 1",
                                    ((ps_code or "").upper(), hit_fuse)).fetchone()
                                if fr:
                                    fuse_dev = fr[0] or ""
                                    rating = (fr[1] or "").strip()
                                    holder = (fr[2] or "").strip()
                            except sqlite3.OperationalError:
                                pass
                            out = {"match": "path", "fuse": hit_fuse,
                                   "fuse_dev": fuse_dev, "rating": rating,
                                   "holder": holder,
                                   "terminal": clean_device_code(start) or start,
                                   "fuse_terminal": clean_device_code(hit_dev) or hit_dev,
                                   "chain": chain, "wires": wires}
            if out is None:
                # fallback po nazwie obwodu bezpiecznika
                try:
                    for fr in mscur.execute(
                            "SELECT device_clean, device_code, rating, holder_code, circuits"
                            "  FROM zuken_ps_fuses WHERE ps_code = ?",
                            ((ps_code or "").upper(),)):
                        cf = _fnorm(fr[4])
                        if cf and (cf == fn or fn in cf or cf in fn):
                            out = {"match": "circuits", "fuse": fr[0] or "",
                                   "fuse_dev": fr[1] or "",
                                   "rating": (fr[2] or "").strip(),
                                   "holder": (fr[3] or "").strip(),
                                   "terminal": "", "fuse_terminal": "",
                                   "chain": [], "wires": []}
                            break
                except sqlite3.OperationalError:
                    pass
        except Exception:
            out = None
        if msconn is not None:
            try:
                msconn.close()
            except Exception:
                pass
        _msup_cache[cache_key] = out
        return out

    for ld in loads_out:
        for p in ld["pins"]:
            for e in p["ends"]:
                # Moduł Axxx (oryginalna logika) lub złącze sterownika
                is_module = bool(_CIRCUIT_MODULE_RE.match(e["clean"] or ""))
                func_text = e.get("function") or ""
                is_ctrl_conn = (e.get("role") == "source" and
                                bool(_CIRCUIT_CTRL_CONN_KEYWORDS.search(func_text)))
                if not is_module and not is_ctrl_conn:
                    continue
                # zasilanie samego modułu (osobny zacisk/gruby przewód,
                # nie przez złącze wyjść) — niezależnie od etykiety wyjścia
                _msup = _module_supply(func_text, e.get("device") or "")
                if _msup:
                    e["module_supply"] = _msup
                lbl = None
                m_mod = re.search(r"#\s*(\d+)", func_text) if is_ctrl_conn else None
                ft_up = func_text.upper() if is_ctrl_conn else ""
                kind_hint = ("input" if re.search(r"\bINPUTS?\b|\bIXP", ft_up)
                             else "output" if re.search(r"\bOUTPUTS?\b|\bOXP", ft_up) else "")
                if e["path"]:
                    for h in reversed(e["path"]):
                        sig_text = h.get("signal_name") or h.get("signal") or ""
                        if sig_text:
                            m_ph = re.match(r"^\d+([A-Z])$", (h.get("signal") or "").upper())
                            lbl = _evpss_signal_label(sig_text, ctrl_parsed,
                                                      controller=cname or "Sterownik",
                                                      module_hint=m_mod.group(1) if m_mod else "",
                                                      phase=m_ph.group(1) if m_ph else "",
                                                      kind_hint=kind_hint)
                            if lbl:
                                break
                # Fallback: nazwa wyjścia/wejścia wywnioskowana z funkcji BOM
                if not lbl and is_ctrl_conn:
                    lbl = _module_label_from_function(func_text, cname or "Sterownik")
                if not lbl:
                    continue
                e["module_label"] = lbl
                # funkcja sterownika ważniejsza niż ogólny opis BOM modułu/złącza
                if not e["function"] or e["function"] == bom_names.get(e["clean"]):
                    e["function"] = lbl["function"] or e["function"]
                # wtyczka modułu: ostatnie złącze przechodnie przed końcem
                prev = e["path"][-1] if e["path"] else None
                if (prev and prev.get("from_clean")
                        and _PASSTHROUGH_DEV_RE.match(prev["from_clean"])):
                    rng = ""
                    if lbl["kind"] == "output":
                        try:
                            rng = ("O1\u2013O8" if int(lbl["code"].split(".")[1]) <= 8
                                   else "O9\u2013O16")
                        except Exception:
                            rng = ""
                    e["plug"] = {"clean": prev["from_clean"],
                                 "label": f'{lbl["module"]} {rng}'.strip()}

    # ── 3c. Granica pojazdu bazowego: końcowe zaciski -RT przy fabrycznym
    # osprzęcie (akumulatory, dystrybutor MIDI, sieć AUX/CHASS) — tor nie
    # "urywa się", tylko wchodzi do osprzętu spoza schematu zabudowy
    try:
        _rt_ends = []
        for ld in loads_out:
            for pin in ld.get("pins") or ():
                for e in pin.get("ends") or ():
                    if _CIRCUIT_RT_RE.match(e.get("clean") or ""):
                        _rt_ends.append(e)
        if _rt_ends:
            _bvconn = get_db()
            try:
                _bvcur = _bvconn.cursor()
                _bci, _bbi = _ps_project_ids(_bvcur, ps_code)
                _bvinfo = {}
                if _bbi:
                    _ph = ",".join("?" for _ in _bbi)
                    for _r in _bvcur.execute(
                            "SELECT d.device_clean, d.function, i.description"
                            " FROM zuken_bom_devices d"
                            " JOIN zuken_bom_items i ON i.id = d.bom_item_id"
                            " WHERE i.project_id IN (" + _ph + ")", _bbi):
                        if _r[0] and _r[0] not in _bvinfo:
                            _bvinfo[_r[0]] = (_r[1] or "", _r[2] or "")
            finally:
                _bvconn.close()
            for e in _rt_ends:
                fn, desc = _bvinfo.get(e["clean"], ("", ""))
                _last = (e.get("path") or [None])[-1] or {}
                bv = base_vehicle_iface(
                    fn or e.get("function") or "", desc,
                    _last.get("signal_name") or _last.get("signal") or "",
                    _last.get("cross_section") or "")
                if bv:
                    e["base_vehicle"] = bv
    except Exception as _bve:
        print(f"[TRACE] base vehicle iface: {_bve}")

    evpss_out = None
    if evpss:
        code = evpss.get("code") or ""
        rules = []
        if code and len(code) > 1:
            pat = re.compile(r"(?<!\d)0?" + re.escape(code[1:]) + r"(?!\d)")
            for r in ctrl.get("controlling_rules") or []:
                txt = (r.get("rule") or "") + " " + " ".join(r.get("actions") or [])
                if code in txt or pat.search(txt):
                    rules.append(r)
        evpss_out = dict(evpss)
        evpss_out["rules"] = rules[:4]

    # ── 4. Metadane złączy: liczba pinów, nr katalogowy, dostawca ─
    conn_meta = {}
    cleans = set()
    used_by_clean = {}

    def _used(dev, cl):
        if dev and cl:
            used_by_clean.setdefault(cl, set()).add(dev)
    for ld in loads_out:
        cleans.add(ld["clean"])
        _used(ld.get("device"), ld["clean"])
        # piny odbiornika + gałęzie obwodu cewki przekaźnika (relay_coils)
        for p in list(ld["pins"]) + list(ld.get("relay_coils") or []):
            for e in p["ends"]:
                cleans.add(e["clean"])
                _used(e.get("device"), e["clean"])
                for h in e["path"]:
                    cleans.add(h.get("from_clean") or "")
                    cleans.add(h.get("to_clean") or "")
                    _used(h.get("from"), h.get("from_clean"))
                    _used(h.get("to"), h.get("to_clean"))
    cleans.discard("")
    if cleans:
        try:
            conn2 = get_db()
            ph = ",".join("?" for _ in cleans)
            for r in conn2.execute(f"""
                SELECT device_code, device_clean, pin_count, description,
                       article_number, supplier
                FROM zuken_ps_connectors
                WHERE device_clean IN ({ph})
                  AND (? = '' OR ps_code = ?) ORDER BY id
            """, (*cleans, ps_code or "", ps_code or "")):
                cm = conn_meta.setdefault(r["device_clean"], {})
                if r["pin_count"] and not cm.get("pins"):
                    cm["pins"] = r["pin_count"]
                if r["description"] and not cm.get("desc"):
                    cm["desc"] = r["description"]
                    if not cm.get("type"):
                        cm["type"] = _connector_type_name(r["description"])
                if r["article_number"] and not cm.get("article"):
                    cm["article"] = r["article_number"]
                if r["supplier"] and not cm.get("supplier"):
                    cm["supplier"] = r["supplier"]
            # artykuły per połówka złącza (X26 vs X26') — w BOM mają
            # rozdzielone pozycje (np. 929505-6 wtyk / 929504-6 gniazdo);
            # przy kilku rewizjach projektu wygrywa najnowsza
            for r in conn2.execute(f"""
                SELECT d.device_code, d.device_clean,
                       i.article_number, i.supplier, i.description
                FROM zuken_bom_devices d
                JOIN zuken_bom_items i ON d.bom_item_id = i.id
                JOIN zuken_projects p ON i.project_id = p.id
                WHERE d.device_clean IN ({ph})
                  AND i.article_number IS NOT NULL AND TRIM(i.article_number) != ''
                  AND (? = '' OR p.ps_codes LIKE '%' || ? || '%')
                ORDER BY p.revision_date DESC, p.id DESC, i.id, d.id
            """, (*cleans, ps_code or "", ps_code or "")):
                # ten sam numer w innym systemie (=RLF-X303 obok =BOX+TWR-X303)
                # to inne urządzenie — bierzemy tylko aparaty z toru
                _ud = used_by_clean.get(r["device_clean"])
                if _ud and r["device_code"] not in _ud:
                    continue
                halves = conn_meta.setdefault(r["device_clean"], {}).setdefault("halves", {})
                sfx = (r["device_code"] or "").split("-")[-1]
                if sfx not in halves:
                    halves[sfx] = {"article": r["article_number"],
                                   "supplier": r["supplier"] or "",
                                   "desc": r["description"] or "",
                                   "image": find_local_component_image(r["article_number"]) or ""}
            conn2.close()
        except Exception:
            pass

    # ── 4b. Oprawki: faktyczny bezpiecznik zamiast limitu 'up to' ─────
    # Krawędź wewnętrzna oprawki pokazuje osadzony element -F (FH15 ->
    # 'F19 20A', nie katalogowe 'up to 30A' z opisu gniazda); opisy
    # oprawek pozbawiamy limitu, a węzeł dostaje 'fuse_label' dla
    # frontendu (etykieta scalonego pinu i nagłówka karty/diagramu).
    has_fuse_hops = fuse_rows or any(
        h.get("internal") == "fuse"
        for ld in loads_out
        for p in list(ld["pins"]) + list(ld.get("relay_coils") or [])
        for e in (p.get("ends") or []) for h in (e.get("path") or []))
    if has_fuse_hops:
        try:
            conn_f = get_db()
            fuse_of, fuse_rt = _fuse_disp(conn_f.cursor())
            conn_f.close()
        except Exception:
            fuse_of, fuse_rt = {}, {}
        fuse_of_clean = {}
        for _hd, _fc in fuse_of.items():
            fuse_of_clean.setdefault(clean_device_code(_hd) or _hd, _fc)

        def _fuse_edge_label(dev):
            """'F19 20A' dla oprawki (z mapy) albo elementu (z zestawu)."""
            c = clean_device_code(dev) or dev or ""
            fc = fuse_of.get(dev) or fuse_of_clean.get(c)
            if fc:
                return fc + (f" {fuse_rt[fc]}" if fuse_rt.get(fc) else "")
            if _FUSE_HOLDER_RE.match(c) or not _FUSE_ELEM_RE.match(c):
                return ""
            rt = fuse_rt.get(c) or ""
            return (f"{c} {rt}" if rt and rt.replace(" ", "") not in c
                    else "")

        def _retouch_end(e):
            for h in (e.get("path") or []):
                if h.get("internal") == "fuse":
                    lbl = _fuse_edge_label(h.get("from") or "")
                    if not lbl:
                        # syntetyczne domknięcie slotu -U: etykieta to sam
                        # kod elementu (F17) — dokładamy prąd i typ z zestawu
                        _il = (h.get("internal_label") or "").strip()
                        _fc0 = _il.split()[0] if _il else ""
                        if (_FUSE_ELEM_RE.match(_fc0)
                                and fuse_rt.get(_fc0)):
                            lbl = f"{_fc0} {fuse_rt[_fc0]}"
                    if lbl:
                        h["internal_label"] = lbl
                if _FUSE_HOLDER_RE.match(h.get("to_clean") or ""):
                    h["to_function"] = _strip_holder_rating_text(
                        h.get("to_function"))
                    fl = _fuse_edge_label(h.get("to") or "")
                    if fl and fl not in (h["to_function"] or ""):
                        h["to_function"] = (
                            (h["to_function"] or "") + f" \u00b7 {fl}"
                        ).strip(" \u00b7")
            if _FUSE_HOLDER_RE.match(e.get("clean") or ""):
                e["function"] = _strip_holder_rating_text(e.get("function"))
                e["desc"] = _strip_holder_rating_text(e.get("desc"))

        for ld in loads_out:
            if _FUSE_HOLDER_RE.match(ld.get("clean") or ""):
                ld["function"] = _strip_holder_rating_text(ld.get("function"))
                ld["desc"] = _strip_holder_rating_text(ld.get("desc"))
            lbl = _fuse_edge_label(ld.get("device") or "")
            if lbl:
                ld["fuse_label"] = lbl
            for p in ld["pins"]:
                for e in (p.get("ends") or []):
                    _retouch_end(e)
            for rc in (ld.get("relay_coils") or []):
                for e in (rc.get("ends") or []):
                    _retouch_end(e)
        for ck, cm in conn_meta.items():
            if not _FUSE_HOLDER_RE.match(ck):
                continue
            cm["desc"] = _strip_holder_rating_text(cm.get("desc"))
            for hv in (cm.get("halves") or {}).values():
                hv["desc"] = _strip_holder_rating_text(hv.get("desc"))

    # ── wycofywanie pętli w ścieżkach końców: szyna w grafie + synteza
    # pinów zapytania potrafią złożyć ścieżkę z oscylacją (ZW→RT10→ZW),
    # bo BFS z odczepu schodzi z powrotem do szyny, która jest już
    # w prefiksie syntezy. Pętla w grafie nieskierowanym jest zawsze
    # redundantna — wycięcie jej zachowuje ciągłość krawędzi.
    def _excise_path_loops(path):
        if not path:
            return path
        out = list(path)
        for _guard in range(40):
            nodes = [(out[0].get("from") or "", out[0].get("from_pin") or "")]
            for h in out:
                nodes.append((h.get("to") or "", h.get("to_pin") or ""))
            seen, cut = {}, None
            for i, n in enumerate(nodes):
                if n in seen:
                    cut = (seen[n], i)
                    break
                seen[n] = i
            if not cut:
                return out
            a, b = cut
            out = out[:a] + out[b:]
        return out

    for _ld in loads_out:
        for _p in (_ld.get("pins") or []):
            for _key in ("ends", "ext_ends"):
                _es = _p.get(_key) or []
                for _e in _es:
                    if _e.get("path"):
                        _e["path"] = _excise_path_loops(_e["path"])
                # deduplikacja końców po wycięciu pętli — przebiegi
                # zwykły/deep odkrywają te same końce różnymi śladami
                if _es:
                    _ded = {}
                    for _e in _es:
                        _ek = ( (_e.get("device") or ""), (_e.get("pin") or ""))
                        if (_ek not in _ded
                                or len(_e.get("path") or []) < len(_ded[_ek].get("path") or [])):
                            _ded[_ek] = _e
                    _p[_key] = list(_ded.values())

    # ── 4c. Ścieżka główna: para końców-kotwic o rozłącznych śladach ────
    # Dwa końce (np. AKU1:+ przez styk K1 i A359 przez szynę AUX) mają
    # ścieżki wychodzące z tego samego nasiona — złożone przez wspólny
    # prefiks dają pełny tor obwodu (+→−, +→+ mostkowanie baterii albo
    # odbiornik↔odbiornik dla torów sygnałowych). Frontend podświetla
    # ten łańcuch jako 'main_path'.
    main_path = None
    main_candidates = []
    try:
        def _anchor_rank(e):
            if e.get("batt") == "+":
                return 0
            if e.get("via_stud"):
                return 1
            if e["role"] in ("source", "terminal"):
                return 2
            if e["role"] in ("gnd", "fuse", "relay") or e.get("batt") == "-":
                return 3
            return 4

        def _is_ground(e):
            return e.get("role") == "gnd" or e.get("batt") == "-"

        def _pair_kind(a, b):
            pa, pb = a.get("batt") == "+", b.get("batt") == "+"
            if pa and pb:
                return "bridge"
            if (pa and _is_ground(b)) or (pb and _is_ground(a)):
                return "power"
            if pa or pb or a.get("via_stud") or b.get("via_stud"):
                return "feed"
            return "signal"

        def _path_nodes(e):
            ns = []
            for h in (e.get("path") or []):
                a = (h.get("from") or "", h.get("from_pin") or "")
                b = (h.get("to") or "", h.get("to_pin") or "")
                if not ns:
                    ns.append(a)
                ns.append(b)
            return ns

        def _rev_hop(h):
            return dict(h, **{"from": h["to"], "to": h["from"],
                              "from_pin": h["to_pin"], "to_pin": h["from_pin"],
                              "from_clean": h["to_clean"],
                              "to_clean": h["from_clean"]})

        cands = []
        for li, ld in enumerate(loads_out[:3]):
            for pi, p in enumerate(ld["pins"]):
                for ei, e in enumerate(p.get("ends") or []):
                    if e.get("path"):
                        cands.append((e, li, pi, ei, False))
        # końce-bezpieczniki (sąsiedzi na szynie) przedłużamy przez element
        # do bieguna baterii — tor dochodzi do źródła zamiast kończyć się
        # na sąsiednim bezpieczniku; przedłużenia trzymamy w pin['ext_ends']
        _n_ext = 0
        _fuse_q = any(_CIRCUIT_FUSE_RE.match(
            clean_device_code(ld.get("device") or "") or "") for ld in loads_out)
        for c in [c for c in cands if c[0].get("role") == "fuse" and _fuse_q]:
            if _n_ext >= 10:
                break
            _n_ext += 1
            ne = _extend_fuse_end(c[0])
            if not ne:
                continue
            _pin = loads_out[c[1]]["pins"][c[2]]
            _pin.setdefault("ext_ends", []).append(ne)
            cands.append((ne, c[1], c[2], len(_pin["ext_ends"]) - 1, True))
        # ten sam koniec bywa odkryty kilkoma przebiegami (zwykły + deep
        # z innymi limitami) — duplikaty wypychały z selekcji końce słabsze
        # rangą (FR10 przy F3) i para przez zapytany element nie mogła
        # powstać; zostawiamy najkrótszą ścieżkę dla danego końca
        _seen_end = {}
        for c in cands:
            _ek = (c[0].get("clean"), c[0].get("pin"), c[1], c[2])
            if _ek not in _seen_end or len(c[0]["path"]) < len(_seen_end[_ek][0]["path"]):
                _seen_end[_ek] = c
        cands = sorted(_seen_end.values(),
                       key=lambda c: len(c[0]["path"]))
        cands.sort(key=lambda c: (_anchor_rank(c[0]), len(c[0]["path"])))
        sel = cands[:12]
        for c in cands[12:]:
            if _is_ground(c[0]) and sum(1 for s in sel if _is_ground(s[0])) < 3:
                sel.append(c)

        if block_cleans:
            # gałąź nie przez blok (np. przewód 207A → FH7 → U2) ginie w
            # górnej dwunastce wśród odnóg bloku — dołóż ją do pary
            _via_blk = lambda c: bool(c[0]["path"]) and (
                c[0]["path"][0].get("to_clean") in block_cleans)
            if any(_via_blk(s) for s in sel):
                for c in cands[12:]:
                    if not _via_blk(c) and sum(
                            1 for s in sel if not _via_blk(s)) < 3:
                        sel.append(c)

        # cokoły przekaźników (X132: wewnętrzna krawędź 'relay' między
        # własnymi pinami): tor 'power' przez własne styki to nie
        # zasilanie odbiornika — zostają pary sygnałowe
        _relay_sock = {li: (ld.get("device") or "")
                       for li, ld in enumerate(loads_out[:3])
                       if (ld.get("device") or "") in set(relay_edges)}

        # 2-pinowe elementy szeregowe z diodą (X168): dla nich obwodem
        # głównym jest zawsze przejście między pinami zapytanego elementu,
        # a nie najkrótsza para odbiorników na tej samej odnodze splice'a.
        _series_li = set()
        for _sli, _sld in enumerate(loads_out[:3]):
            _series_txt0 = "{} {}".format(_sld.get("function") or "",
                                          _sld.get("desc") or "")
            if (len(_sld.get("pins") or []) == 2
                    and re.search(r"\bdiod", _series_txt0, re.IGNORECASE)):
                _series_li.add(_sli)
            # element topikowy z parowania terms (oprawka nieobecna
            # w raporcie) też jest szeregowym elementem 2-pinowym: bez
            # tego para zasilanie↔zasilanie przez własne piny jest
            # odrzucana (w grafie jest krawędź terminal↔terminal, nie
            # pin↔pin elementu) i obwód główny skleja obce gałęzie
            # wspólnej szyny zamiast przejść przez zapytany bezpiecznik.
            if (len(_sld.get("pins") or []) == 2
                    and _CIRCUIT_FUSE_RE.match(
                        clean_device_code(_sld.get("device") or "") or "")):
                _series_li.add(_sli)

        # urządzenia zapytania — para sklejona z odnóg, która w ogóle nie
        # przechodzi przez zapytany element (np. dwie gałęzie tej samej
        # szyny: bateria→ZW→obcy bezpiecznik), to nie obwód zapytanego
        # urządzenia, tylko artefakt wspólnego zasilania — degradowana
        # w rankingu par; wygrywa tor prowadzący przez seed.
        _seed_devs = {ld.get("device") or "" for ld in loads_out[:3]}
        def _touches_seed(hops):
            for h in hops:
                if ((h.get("from") or "") in _seed_devs
                        or (h.get("to") or "") in _seed_devs):
                    return True
            return False

        found = []
        for i, ca0 in enumerate(sel):
            for cb0 in sel[i + 1:]:
                ca, cb = ca0, cb0
                # zasilanie zawsze nad masą (tor +→− rysowany z góry na dół)
                if _is_ground(ca[0]) and not _is_ground(cb[0]):
                    ca, cb = cb, ca
                a, b = ca[0], cb[0]
                # para na tym samym punkcie (dwa końce na tym samym
                # biegunie baterii / zacisku) to pętla, nie obwód
                if (a["clean"], a.get("pin")) == (b["clean"], b.get("pin")):
                    continue
                na, nb = _path_nodes(a), _path_nodes(b)
                if not na or not nb:
                    continue
                L = 0
                while (L < min(len(na), len(nb)) and na[L] == nb[L]):
                    L += 1
                if L > 3:
                    continue
                if L == 0:
                    sa, sb = na[0], nb[0]
                    if sa[0] != sb[0]:
                        continue
                    row = (adj.get(sa) or {}).get(sb) \
                        or (adj.get(sb) or {}).get(sa)
                    if row is None:
                        # odbiornik: zasilanie na jednym pinie, masa na
                        # drugim — prąd płynie PRZEZ aparat (krawędź 'device').
                        # Element szeregowy 2-pinowy (np. dioda X168) też jest
                        # przejściem między swoimi pinami, mimo że obie strony
                        # są w torze plusa/sygnału — bez tego wyjątku ścieżka
                        # główna omijała zapytany element i sklejała odnogi
                        # dopiero za splice'em.
                        series_dev = (ca[1] == cb[1] and ca[2] != cb[2]
                                      and ca[1] in _series_li)
                        if _is_ground(a) == _is_ground(b) and not series_dev:
                            continue
                        row = {"_internal": "device",
                               "_internal_label": clean_device_code(sa[0]) or sa[0]}
                    # sklejenie końców z dwóch pinów własnego cokołu
                    # przekaźnika krawędzią 'relay' — to nie jest
                    # zasilanie odbiornika, tylko styki zapytanego
                    # urządzenia; pary sygnałowe zostają
                    if (isinstance(row, dict)
                            and row.get("_internal") == "relay"
                            and sa[0] == sb[0]
                            and sa[0] in set(_relay_sock.values())
                            and _pair_kind(a, b) != "signal"):
                        continue
                    hops = [_rev_hop(h) for h in reversed(a["path"])]
                    hops.append(_wire_hop(sa[0], sa[1], sb[0], sb[1], row))
                    hops.extend(b["path"])
                else:
                    hops = [_rev_hop(h) for h in reversed(a["path"][L - 1:])]
                    hops.extend(b["path"][L - 1:])
                # tory rozchodzące się dopiero na bloku (zwora) to odnogi
                # sąsiednich obwodów — przelot zapytanego elementu
                # (zasilanie ↔ odbiornik) ma pierwszeństwo
                blk_split = int(L > 1 and (clean_device_code(na[L - 1][0])
                                           or na[L - 1][0]) in block_cleans)
                series_pen = int(ca[1] == cb[1] and ca[1] in _series_li
                                 and ca[2] == cb[2])
                seed_miss = int(bool(_seed_devs - {""})
                                and not _touches_seed(hops))
                score = (series_pen, seed_miss, blk_split,
                         _anchor_rank(a) + _anchor_rank(b),
                         len(a["path"]) + len(b["path"]))
                found.append((score, hops, ca, cb))
        found.sort(key=lambda f: f[0])

        def _cand_dict(f):
            (_s, hops, ca, cb) = f
            return {"kind": _pair_kind(ca[0], cb[0]), "hops": hops,
                    "a": {"li": ca[1], "pi": ca[2], "ei": ca[3], "ext": ca[4]},
                    "b": {"li": cb[1], "pi": cb[2], "ei": cb[3], "ext": cb[4]},
                    "a_label": (ca[0]["clean"] + (":" + ca[0]["pin"]
                                                  if ca[0].get("pin") else "")),
                    "b_label": (cb[0]["clean"] + (":" + cb[0]["pin"]
                                                  if cb[0].get("pin") else ""))}

        kind_n, seen_pairs = {}, set()
        for f in found:
            cd = _cand_dict(f)
            key = (f[2][0]["clean"], f[2][0].get("pin"),
                   f[3][0]["clean"], f[3][0].get("pin"))
            if key in seen_pairs or kind_n.get(cd["kind"], 0) >= 2:
                continue
            seen_pairs.add(key)
            kind_n[cd["kind"]] = kind_n.get(cd["kind"], 0) + 1
            main_candidates.append(cd)
            if len(main_candidates) >= 6:
                break
        if found:
            best = found[0]
            main_path = {"hops": best[1],
                         "a": {"clean": best[2][0]["clean"],
                               "pin": best[2][0]["pin"],
                               "role": best[2][0]["role"],
                               "function": best[2][0].get("function") or ""},
                         "b": {"clean": best[3][0]["clean"],
                               "pin": best[3][0]["pin"],
                               "role": best[3][0]["role"],
                               "function": best[3][0].get("function") or ""},
                         "end_a": best[2][0], "end_b": best[3][0],
                         "kind": _pair_kind(best[2][0], best[3][0])}
            # najlepsza para zawsze pierwsza na liście kandydatów
            bk = (best[2][0]["clean"], best[2][0].get("pin"),
                  best[3][0]["clean"], best[3][0].get("pin"))
            main_candidates.sort(
                key=lambda c: 0 if (c["a_label"], c["b_label"]) == (
                    bk[0] + (":" + bk[1] if bk[1] else ""),
                    bk[2] + (":" + bk[3] if bk[3] else "")) else 1)
    except Exception:
        main_path = None
        main_candidates = []

    # Reworki projektu — frontend oznacza badge ⚠️ węzły-złącza objęte reworkiem
    reworks = list_reworks(ps_code) if ps_code else []

    # Alternatywy przy zapytaniu niejednoznacznym ('30A' = przewód LUB
    # prąd bezpiecznika): główna odpowiedź + chipy konkurencyjnych sensów.
    alternates = []
    if re.fullmatch(r"[0-9][0-9A-Z.,]*A?", q.strip(), re.IGNORECASE):
        try:
            conn_a = get_db()
            cur_a = conn_a.cursor()
            # bezpieczniki o prądzie == zapytanie ('30A' ~ '30 A' ~ '7,5A')
            qn = re.sub(r"[^0-9.,]", "", q.strip()).replace(",", ".")
            qn = qn.rstrip(".")
            if qn and resolved.get("kind") != "relay":
                try:
                    rated = {}
                    for r in cur_a.execute(
                            "SELECT device_clean, rating FROM zuken_ps_fuses"
                            " WHERE (? = '' OR ps_code = ?) ORDER BY id",
                            (ps_code or "", ps_code or "")):
                        rn = re.sub(r"[^0-9.,]", "",
                                    r["rating"] or "").replace(",", ".")
                        rn = rn.rstrip(".")
                        if rn and rn == qn:
                            rated[r["device_clean"]] = (
                                (r["rating"] or "").strip())
                    # pomiń trafienie już pokazane jako główna odpowiedź
                    for cl, rt in sorted(rated.items(),
                                         key=lambda kv: _natural_sort_key(kv[0])):
                        if (dev_q and cl.upper() == dev_q
                                and resolved.get("kind") == "device"):
                            continue
                        # pomiń bezpiecznik już będący główną odpowiedzią
                        if re.search(r"(?<![A-Z0-9])" + re.escape(cl.upper())
                                     + r"(?![A-Z0-9])",
                                     (resolved.get("label") or "").upper()):
                            continue
                        alternates.append({"kind": "fuse", "q": cl,
                                           "label": f"{cl} {rt}".strip()})
                except Exception:
                    pass
            # przewód o tym numerze (raport + napisy przy -RT w PDF)
            if resolved.get("kind") == "device" and not resolved.get("wire"):
                wn = _wire_number_nodes(cur_a, conn_ids, q)
                if not wn:
                    wn = (_ps_wire_label_nodes(cur_a, conn_ids, ps_code, adj)
                          .get(q.strip().upper()) or set())
                if wn:
                    alternates.append({"kind": "wire", "q": q.strip(),
                                       "label": q.strip()})
            conn_a.close()
        except Exception:
            pass

    # odnogi bloków (zwor): tylko elementy przykręcone bezpośrednio do bloku
    # (końcówka -RT + jej przewód na drugą stronę) — diagram rysuje je
    # zamiast pełnych torów za blokiem
    block_taps = {}
    for _bd in block_devs_map:
        _hub = (_bd, "")
        if _hub not in adj:
            continue
        _taps = []
        for _nb, _row in adj[_hub].items():
            _ent = _nb
            _hrow = _row
            if _nb[0] == _bd:
                _cands = [(p, r) for p, r in adj.get(_nb, {}).items()
                          if p != _hub and p[0] != _bd
                          and not (isinstance(r, dict) and r.get("_internal"))]
                if not _cands:
                    continue
                _ent, _hrow = _cands[0]
                _wire = None
                _peer = None
            else:
                _wire = _peer = None
                for _p, _r in adj.get(_nb, {}).items():
                    if _p == _hub or (isinstance(_r, dict)
                                      and _r.get("_internal")):
                        continue
                    _peer, _wire = _p, _wire_hop(_nb[0], _nb[1], _p[0], _p[1], _r)
                    break
            _pdev = _peer[0] if _peer else ""
            _taps.append({
                "device": _ent[0], "pin": _ent[1],
                "clean": clean_device_code(_ent[0]) or _ent[0],
                "function": ((dev_funcs.get(_pdev) or dev_funcs.get(_ent[0])
                              or "") if _pdev else (dev_funcs.get(_ent[0]) or "")),
                "hop": _wire_hop(_bd, "", _ent[0], _ent[1], _hrow),
                "wire": _wire})
        _taps.sort(key=lambda t: _natural_sort_key(t["device"]))
        block_taps[_bd] = _taps

    # końcówka -RT, która nie jest szpilką żadnego aparatu/bieguna/szyny
    # (brak syntetycznej krawędzi stud/battery/busbar na jej węźle), to
    # zwykły koniec przewodu — pokazujemy ją jako odbiornik/odnogę, nie
    # jako 'zasilanie' (RT17 przy F18 = przewód do windy, nie punkt
    # dystrybucji). Role 'terminal' zużyły już wcześniejsze przebiegi
    # (dobór strony zasilania elementów -F), więc degradacja na końcu.
    for _ld in loads_out:
        for _p in _ld.get("pins") or ():
            _degraded = False
            for _e in _p.get("ends") or ():
                if _e.get("role") != "terminal":
                    continue
                _nd = (_e.get("device") or "", _e.get("pin") or "")
                if any(isinstance(_rr, dict)
                       and _rr.get("_internal") in ("stud", "battery",
                                                  "busbar")
                       for _rr in adj.get(_nd, {}).values()):
                    continue
                _e["role"] = "load"
                _degraded = True
            if _degraded and _p.get("role") == "feed":
                # rola pinu liczona na rolach sprzed degradacji — strona
                # z samymi ślepymi końcówkami to odbiornik, nie zasilanie
                if all(e.get("role") == "gnd" or e.get("batt") == "-"
                       for e in _p["ends"]):
                    _p["role"] = "gnd"
                elif not any(e.get("batt") or e.get("via_stud")
                             or e.get("role") in ("source", "terminal",
                                                  "fuse", "relay", "gnd")
                             for e in _p["ends"]):
                    _p["role"] = "other"

    return {"ok": True, "query": q, "resolved": resolved, "ps_code": ps_code,
            "evpss": evpss_out, "loads": loads_out, "main_path": main_path, "main_candidates": main_candidates,
            "block_taps": block_taps,
            "more_signals": more_signals, "conn_meta": conn_meta,
            "circuit_history": _circuit_defect_history(ps_code, loads_out, main_path, lang=lang),
            "reworks": reworks, "alternates": alternates[:8]}


_BASEVEH_BATTERY_RE = re.compile(r"^(?:AUX|CHASS)(?:\s+|-)Battery\b", re.I)
_BASEVEH_FEED_RE = re.compile(r"^(?:AUX|CHASS)(?:\s*-|\s*$)", re.I)
_BASEVEH_FUSETERM_RE = re.compile(r"MIDIVAL|fuse\s*terminal", re.I)


def base_vehicle_iface(function="", desc="", signal_name="", cross_section=""):
    """Końcówka na granicy pojazdu bazowego — fabryczny osprzęt zepfy
    (Sprinter 2×AKU: akumulatory, dystrybutor z bezpiecznikami 150A MIDI,
    sieć AUX/CHASS), którego nie ma w BOM ani raporcie, bo nie jest
    częścią zabudowy. Zwraca 'battery'/'factory_fuse'/'factory_feed' lub None."""
    fn = (function or "").strip()
    if _BASEVEH_BATTERY_RE.search(fn):
        return "battery"
    if _BASEVEH_FUSETERM_RE.search(desc or ""):
        return "factory_fuse"
    try:
        cs = float(str(cross_section or "").replace(",", ".") or 0)
    except (ValueError, TypeError):
        cs = 0.0
    if cs >= 16 and (_BASEVEH_FEED_RE.match(fn) or
                     _BASEVEH_FEED_RE.match((signal_name or "").strip())):
        return "factory_feed"
    return None


_DEFECT_DEV_RE = re.compile(
    r"\b(?:X-?[0-9]{1,4}[A-Z]?|F-?[0-9]{1,3}[A-Z]?|FH[0-9]+|FR[0-9]+|RT[0-9]+|SP[0-9]+|K[0-9]{1,3}[A-Z]?|M[0-9]{1,3})\b")


def _defect_device_index(cur):
    """Indeks urządzeń wymienionych w rejestrze usterek:
    {device_clean: [wpis]}. Tekst: element/typ/opis usterki + tytuł/opis
    wariantów. Wpis: rekord + najlepszy pasujący wariant (jeśli symbol
    pochodzi z wariantu)."""
    idx = {}
    rows = cur.execute("""
        SELECT r.id AS record_id, r.projekt, r.klient, r.element, r.typ,
               r.opisProblem, r.created, s.id AS solution_id, s.numer,
               s.tytul, s.opis
        FROM records r LEFT JOIN solutions s ON s.record_id = r.id
        ORDER BY r.created DESC;""").fetchall()
    recs = {}
    for r in rows:
        rid = r["record_id"]
        rec = recs.get(rid)
        if rec is None:
            rec = recs[rid] = {
                "record_id": rid, "projekt": r["projekt"] or "",
                "klient": r["klient"] or "", "element": r["element"] or "",
                "typ": r["typ"] or "", "created": r["created"] or "",
                "solutions": [], "devices": {}}
        if r["solution_id"]:
            rec["solutions"].append({"id": r["solution_id"], "numer": r["numer"],
                                     "tytul": r["tytul"] or "", "opis": r["opis"] or ""})
        parts = [(r["element"] or ""), (r["typ"] or ""), (r["opisProblem"] or ""),
                 (r["tytul"] or ""), (r["opis"] or "")]
        for sym in _DEFECT_DEV_RE.findall(" ".join(parts).upper()):
            cl = (clean_device_code(sym) or sym).upper()
            if len(cl) < 2 or not re.match(r"^[A-Z]{1,2}\d", cl):
                continue
            # wariant z symbolem wygrywa jako przypisanie
            cur_sol = r["solution_id"] if (sym in (r["tytul"] or "").upper()
                                           or sym in (r["opis"] or "").upper()) else None
            prev = rec["devices"].get(cl)
            if prev is None or (cur_sol and not prev):
                rec["devices"][cl] = cur_sol or (prev or None)
    for rec in recs.values():
        for dev, sol in rec["devices"].items():
            idx.setdefault(dev, []).append((rec, sol))
    return idx


def _circuit_defect_history(ps_code, loads_out, main_path, lang="pl", limit=8):
    """Usterki historyczne dotykające urządzeń tego obwodu. Ranga:
    exact = wspomniane złącze zapytania, feed/gnd = urządzenie na torze
    zasilania/masy, end = inne złącze-koniec obwodu."""
    try:
        dev_tier = {}   # device_clean -> tier int (0 najmocniejszy)

        def _mark(dev, tier):
            cl = (clean_device_code(dev or "") or "").upper()
            if not cl or len(cl) < 2:
                return
            if cl not in dev_tier or tier < dev_tier[cl]:
                dev_tier[cl] = tier

        for ld in loads_out or []:
            _mark(ld.get("clean") or ld.get("device"), 0)
            for pin in ld.get("pins") or ():
                tier = 1 if pin.get("role") == "feed" else 2 if pin.get("role") == "gnd" else 3
                for e in pin.get("ends") or ():
                    _mark(e.get("clean") or e.get("device"), 3)
                    for h in e.get("path") or []:
                        _mark(h.get("from_clean"), tier)
                        _mark(h.get("to_clean"), tier)
        for h in (main_path or {}).get("hops") or []:
            _mark(h.get("from_clean"), 1)
            _mark(h.get("to_clean"), 1)
        if not dev_tier:
            return []
        conn = get_db()
        try:
            idx = _defect_device_index(conn.cursor())
        finally:
            conn.close()
        target_ps = (ps_code or "").strip().upper()
        hits = {}
        for dev, tier in dev_tier.items():
            for rec, sol in idx.get(dev) or []:
                h = hits.get(rec["record_id"])
                if h is None:
                    h = hits[rec["record_id"]] = {
                        "record_id": rec["record_id"], "projekt": rec["projekt"],
                        "klient": rec["klient"], "element": rec["element"],
                        "typ": rec["typ"], "created": rec["created"],
                        "devices": [], "tier": 9, "solutions": rec["solutions"],
                        "solution_id": None}
                h["tier"] = min(h["tier"], tier)
                if dev not in h["devices"]:
                    h["devices"].append(dev)
                if sol:
                    h["solution_id"] = h["solution_id"] or sol
        out = sorted(hits.values(),
                     key=lambda h: (0 if (h["projekt"] or "").strip().upper() == target_ps else 1,
                                    h["tier"], -len(h["devices"])))
        for h in out:
            h["devices"] = sorted(h["devices"])[:8]
            h["n_solutions"] = len(h["solutions"])
            h["solution_titles"] = [sl.get("tytul") or "" for sl in h["solutions"][:3]]
            h.pop("solutions", None)
            h["same_ps"] = (h["projekt"] or "").strip().upper() == target_ps
        return out[:limit]
    except Exception as e:
        print(f"[TRACE] circuit defect history: {e}")
        return []


def get_ps_connector_types(ps_code):
    """Lekka lista złączy PS (bez pinoutu) z artykułem/opisem obu źródeł —
    do raportu typów złączy bez rysunku (rozpoznawanie rodzin jest we frontendzie).
    Artykuł połówki z BOM ma pierwszeństwo, jak w conn_meta diagramu obwodu."""
    if not ps_code:
        return {"items": []}
    ps_code = str(ps_code).strip().upper()
    init_zuken_tables()
    conn = get_db()
    halves = {}
    for r in conn.execute("""
        SELECT d.device_code, i.article_number, i.description
        FROM zuken_bom_devices d
        JOIN zuken_bom_items i ON d.bom_item_id = i.id
        JOIN zuken_projects p ON i.project_id = p.id
        WHERE p.ps_codes LIKE '%' || ? || '%'
          AND i.article_number IS NOT NULL AND TRIM(i.article_number) != ''
        ORDER BY p.revision_date DESC, p.id DESC, i.id, d.id
    """, (ps_code,)):
        halves.setdefault(r["device_code"], (r["article_number"], r["description"] or ""))
    items = []
    for r in conn.execute("""
        SELECT device_code, device_clean, pin_count, description, article_number, supplier
        FROM zuken_ps_connectors WHERE ps_code = ? ORDER BY id
    """, (ps_code,)):
        h = halves.get(r["device_code"])
        items.append({
            "device_code": r["device_code"], "device_clean": r["device_clean"],
            "pin_count": r["pin_count"] or 0, "supplier": r["supplier"] or "",
            "article_number": (h[0] if h else "") or r["article_number"] or "",
            "description": (h[1] if h else "") or r["description"] or "",
        })
    conn.close()
    return {"items": items}


def get_conn_pinouts():
    """Pinouty złączy wprowadzone ręcznie — słownik {ARTYKUŁ(upper): {rows, cols,
    gender, map, note}}. map = lista row-major z etykietą pinu ('' = puste gniazdo,
    'x' = poza wkładką/obudową). pins_map może być też obiektem
    {"map": [...], "devices": {"QC13": {"1": "4"}}, "unverified": true,
     "latchSide": "left"} —
    devices wiąże rysunek z urządzeniem (terminal w obcej obudowie,
    np. QC13 → wtyk RBA 2) i tłumaczy pin urządzenia na etykietę komory.
    latchSide "left"/"right" rysuje zatrzask na bocznej ściance obudowy
    (np. Carling VCH-01) zamiast u góry/dołu."""
    conn = get_db()
    try:
        out = {}
        for r in conn.execute(
                "SELECT article, rows, cols, gender, pins_map, note"
                " FROM zuken_conn_pinouts"):
            try:
                mp = json.loads(r["pins_map"] or "[]")
            except Exception:
                mp = []
            devices, unverified, latch_side = {}, False, ""
            if isinstance(mp, dict):
                devices = mp.get("devices") or {}
                unverified = bool(mp.get("unverified"))
                latch_side = str(mp.get("latchSide") or "")
                mp = mp.get("map") or []
            art = (r["article"] or "").strip().upper()
            if not art:
                continue
            it = {
                "rows": r["rows"], "cols": r["cols"],
                "gender": r["gender"] or "F",
                "map": [str(p) for p in mp],
                "note": r["note"] or ""}
            if devices:
                it["devices"] = devices
            if unverified:
                it["unverified"] = True
            if latch_side:
                it["latchSide"] = latch_side
            out[art] = it
        return out
    finally:
        conn.close()


def save_conn_pinout(article, rows, cols, pins_map, gender="F", note="",
                     devices=None, unverified=None, latch_side=None):
    """Zapisuje/aktualizuje ręczny pinout złącza dla numeru artykułu.
    devices/unverified/latch_side → pins_map w formie-obiekt
    (patrz get_conn_pinouts)."""
    payload = [str(p) for p in pins_map]
    if devices is not None or unverified is not None or latch_side:
        payload = {"map": payload}
        if devices:
            payload["devices"] = devices
        if unverified:
            payload["unverified"] = True
        if latch_side:
            payload["latchSide"] = str(latch_side)
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO zuken_conn_pinouts"
            " (article, rows, cols, gender, pins_map, note, updated_at)"
            " VALUES (?,?,?,?,?,?,?)"
            " ON CONFLICT(article) DO UPDATE SET rows=excluded.rows,"
            " cols=excluded.cols, gender=excluded.gender,"
            " pins_map=excluded.pins_map, note=excluded.note,"
            " updated_at=excluded.updated_at",
            (article.strip().upper(), int(rows), int(cols),
             str(gender or "F").upper()[:1],
             json.dumps(payload),
             note or "",
             datetime.now().isoformat(timespec="seconds")))
        conn.commit()
    finally:
        conn.close()


def delete_conn_pinout(article):
    """Usuwa ręczny pinout złącza."""
    conn = get_db()
    try:
        conn.execute("DELETE FROM zuken_conn_pinouts WHERE article=?",
                     ((article or "").strip().upper(),))
        conn.commit()
    finally:
        conn.close()


def _get_ps_connectors_impl(ps_code, search="", system_filter="", limit=100, offset=0, lang="pl"):
    """Pobiera listę złączy z pinoutem dla projektu PS z filtrowaniem i paginacją."""
    if not ps_code:
        return {"items": [], "total": 0}
    ps_code = str(ps_code).strip().upper()
    init_zuken_tables()

    conn = get_db()
    cur = conn.cursor()

    # Sprawdź czy tabela zawiera już dane dla tego PS
    cur.execute("SELECT COUNT(*) FROM zuken_ps_connectors WHERE ps_code = ?;", (ps_code,))
    cnt = cur.fetchone()[0]
    if cnt == 0:
        # Automatyczne wygenerowanie przy pierwszym odczycie
        conn.close()
        generate_ps_technical_summaries(ps_code, lang=lang)
        conn = get_db()
        cur = conn.cursor()

    conditions = ["ps_code = ?"]
    params = [ps_code]

    if system_filter:
        conditions.append("system = ?")
        params.append(system_filter.strip())

    if search:
        q_like = f"%{search.strip()}%"
        conditions.append("""
            (device_code LIKE ? OR device_clean LIKE ? OR article_number LIKE ? OR
             supplier LIKE ? OR description LIKE ? OR location_desc LIKE ? OR pins_json LIKE ?)
        """)
        params.extend([q_like, q_like, q_like, q_like, q_like, q_like, q_like])

    where_str = "WHERE " + " AND ".join(conditions)

    cur.execute(f"SELECT COUNT(*) FROM zuken_ps_connectors {where_str};", params)
    total_count = cur.fetchone()[0]

    cur.execute(f"""
        SELECT * FROM zuken_ps_connectors
        {where_str}
        ORDER BY system, location, device_clean
        LIMIT ? OFFSET ?;
    """, params + [limit, offset])

    rows = cur.fetchall()
    rework_map = get_rework_map(ps_code)
    items = []
    for r in rows:
        d = dict(r)
        d["pins"] = json.loads(d.get("pins_json") or "[]")
        if d.get("article_number"):
            d["image_url"] = find_local_component_image(d["article_number"]) or d.get("image_url") or ""
        rw = rework_map.get((d.get("device_clean") or d.get("device_code") or "").upper()) or []
        d["reworks"] = [{"id": x["id"], "title": x["title"], "status": x["status"],
                         "pin_changes": x["pin_changes"]} for x in rw]
        items.append(d)

    # "Drugi koniec przewodu" — przejdź grafem połączeń przez złącza/rozgałęźniki
    # do końcowych urządzeń (diagnostyka: skąd sygnał faktycznie przychodzi).
    conn_ids, bom_ids = _ps_project_ids(cur, ps_code)
    adj = _wire_adjacency(cur, conn_ids)
    if adj:
        glossary = get_glossary_dict()
        dev_funcs = _device_function_map(cur, bom_ids)
        for d in items:
            dev = d.get("device_code") or ""
            for pin in d.get("pins") or []:
                for c in pin.get("connections") or []:
                    _annotate_wire_far_end(c, dev, pin.get("pin"), adj, glossary, dev_funcs, lang=lang)

    conn.close()
    return {
        "items": items,
        "total": total_count,
        "ps_code": ps_code,
        "limit": limit,
        "offset": offset
    }


_PDF_READERS = {}
_PDF_PAGE_LABELS = {}
_FUSE_LIST_CACHE = {}


def _min_cost_pairs(edges, n_left, n_right):
    """Min-costowe skojarzenie dwudzielne (algorytm węgierski): lewa strona
    (bezpieczniki) -> prawa (oprawki/przekaźniki) na stronie schematu.
    edges: (cost, left_idx, right_idx). Zwraca {left_idx: right_idx};
    pozycja bez dobrej krawędzi może zostać nieskojarzona (koszt UNMATCH)."""
    INF = 10 ** 9
    UNMATCH = 200 * 200  # > maks. realnego dystansu (140/90 pt)
    n, m = n_left, n_right + n_left
    cost = [[INF] * m for _ in range(n)]
    for c, li, ri in edges:
        if c < cost[li][ri]:
            cost[li][ri] = c
    for li in range(n):
        for k in range(n):
            cost[li][n_right + k] = UNMATCH
    u = [0.0] * (n + 1)
    v = [0.0] * (m + 1)
    p = [0] * (m + 1)
    way = [0] * (m + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [float("inf")] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = float("inf")
            j1 = 0
            for j in range(1, m + 1):
                if used[j]:
                    continue
                cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                if cur < minv[j]:
                    minv[j] = cur
                    way[j] = j0
                if minv[j] < delta:
                    delta = minv[j]
                    j1 = j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while j0:
            p[j0] = p[way[j0]]
            j0 = way[j0]
    res = {}
    for j in range(1, m + 1):
        if 0 < p[j] <= n and j <= n_right:
            res[p[j] - 1] = j - 1
    return res


def _pdf_page_label_positions(schem_id, filepath, page_num, file_mtime=None):
    """Etykiety urządzeń (-F/-FH/-U/-RT) z pozycjami (x, y) na stronie schematu.
    Etykiety skrzynek -U są często wewnątrz symbolu i nie trafiają do raw_text,
    więc parowanie robimy na współrzędnych. Cache: pamięć procesu + tabela
    zuken_pdf_labelpos (unieważniana po mtime pliku)."""
    key = (schem_id, filepath, page_num)
    if key in _PDF_PAGE_LABELS:
        return _PDF_PAGE_LABELS[key]
    items = None
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT labels_json FROM zuken_pdf_labelpos
        WHERE schematic_id = ? AND page_number = ?
          AND COALESCE(file_mtime, -1) = ?;
    """, (schem_id, page_num, file_mtime if file_mtime is not None else -1))
    row = cur.fetchone()
    if row is not None:
        try:
            items = [tuple(t) for t in json.loads(row[0])]
        except (ValueError, TypeError):
            items = None
    if items is None:
        items = []
        ok = True
        if pypdf is not None:
            try:
                reader = _PDF_READERS.get(filepath)
                if reader is None:
                    reader = pypdf.PdfReader(filepath)
                    _PDF_READERS[filepath] = reader
                if 1 <= page_num <= len(reader.pages):
                    label_re = re.compile(r'-(?:FH|FR|F|RT|U|K|X)\d+[A-Za-z]*')

                    def _vis(text, cm, tm, font, size):
                        t = (text or "").strip()
                        if label_re.fullmatch(t):
                            x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
                            y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
                            items.append((x, y, t))

                    reader.pages[page_num - 1].extract_text(visitor_text=_vis)
            except Exception:
                # błąd ekstrakcji (np. lock/reader) — NIE cache'ujemy,
                # żeby kolejne wywołanie mogło ponowić; zostają
                # częściowo zebrane etykiety zamiast pustki
                ok = False
        if ok:
            try:
                cur.execute("""
                    INSERT OR REPLACE INTO zuken_pdf_labelpos
                        (schematic_id, page_number, file_mtime, labels_json)
                    VALUES (?, ?, ?, ?);
                """, (schem_id, page_num, file_mtime, json.dumps(items)))
                conn.commit()
            except sqlite3.OperationalError:
                conn.rollback()   # zapis cache best-effort
    conn.close()
    _PDF_PAGE_LABELS[key] = items
    return items


_PDF_PAGE_TEXT = {}


def _pdf_page_text_positions(schem_id, filepath, page_num, file_mtime=None):
    """Tokeny tekstu strony z pozycjami (x, y): etykiety urządzeń jak
    _pdf_page_label_positions + dodatkowo prądy '5A', słowa CAPS (nazwy
    skrzynek, sygnały feedów), gołe litery/cyfry siatki. Cache: pamięć
    procesu + tabela zuken_pdf_textpos (unieważniana po mtime)."""
    key = (schem_id, filepath, page_num)
    if key in _PDF_PAGE_TEXT:
        return _PDF_PAGE_TEXT[key]
    items = None
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT tokens_json FROM zuken_pdf_textpos
        WHERE schematic_id = ? AND page_number = ?
          AND COALESCE(file_mtime, -1) = ?;
    """, (schem_id, page_num, file_mtime if file_mtime is not None else -1))
    row = cur.fetchone()
    if row is not None:
        try:
            _d = json.loads(row[0])
            if isinstance(_d, dict) and _d.get('v') == 4:
                items = [tuple(t) for t in _d['items']]
        except (ValueError, TypeError):
            items = None
    if items is None:
        items = []
        ok = True
        if pypdf is not None:
            try:
                reader = _PDF_READERS.get(filepath)
                if reader is None:
                    reader = pypdf.PdfReader(filepath)
                    _PDF_READERS[filepath] = reader
                if 1 <= page_num <= len(reader.pages):
                    _w = r'[A-Z][A-Z0-9_+#/]{1,24}'
                    tok_re = re.compile(
                        r'-[A-Z]{1,3}\d+(?:#\d+)?[A-Za-z\']*'
                        r'|=[A-Z]+\+[A-Z]+-[A-Z]+\d+'
                        r'|=[A-Z0-9]+|\+[A-Z0-9]+'
                        r'|\d{1,3}(?:[.,]\d+)?A'
                        r'|' + _w + r'(?: ' + _w + r'){0,3}'
                        r'|[A-Z]|\d+'
                        r'|[+\u2212\u2013\u2014-]')

                    def _vis(text, cm, tm, font, size):
                        t = (text or "").strip()
                        if tok_re.fullmatch(t):
                            x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
                            y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
                            items.append((x, y, t))

                    reader.pages[page_num - 1].extract_text(visitor_text=_vis)
            except Exception:
                ok = False   # jak wyżej: brak cache, ponowi przy następnym użyciu
        if ok:
            try:
                cur.execute("""
                    INSERT OR REPLACE INTO zuken_pdf_textpos
                        (schematic_id, page_number, file_mtime, tokens_json)
                    VALUES (?, ?, ?, ?);
                """, (schem_id, page_num, file_mtime,
                      json.dumps({'v': 4, 'items': items})))
                conn.commit()
            except sqlite3.OperationalError:
                conn.rollback()   # zapis cache best-effort (lock przy insertach)
    conn.close()
    _PDF_PAGE_TEXT[key] = items
    return items


_PDF_PAGE_SEGS = {}


def _pdf_page_line_segments(filepath, page_num):
    """Odcinki poziome/pionowe strony schematu (operatory m/l/re),
    w jednostkach strony — do wykrywania narysowanych szyn-zwór
    w skrzynkach bezpieczników. Cache: pamięć procesu."""
    key = (filepath, page_num)
    if key in _PDF_PAGE_SEGS:
        return _PDF_PAGE_SEGS[key]
    hseg, vseg = [], []
    if pypdf is not None:
        try:
            reader = _PDF_READERS.get(filepath)
            if reader is None:
                reader = pypdf.PdfReader(filepath)
                _PDF_READERS[filepath] = reader
            if 1 <= page_num <= len(reader.pages):
                st = {"m": None}

                def _tx(a0, a1, cm):
                    return (a0 * cm[0] + a1 * cm[2] + cm[4],
                            a0 * cm[1] + a1 * cm[3] + cm[5])

                def _vop(op, args, cm, tm):
                    op = op.decode() if isinstance(op, bytes) else op
                    try:
                        a = [float(x) for x in args]
                    except (TypeError, ValueError):
                        st["m"] = None
                        return
                    if op == "m":
                        st["m"] = _tx(a[0], a[1], cm)
                    elif op == "l":
                        if st.get("m"):
                            x1, y1 = st["m"]
                            x2, y2 = _tx(a[0], a[1], cm)
                            if abs(y2 - y1) < 0.7:
                                hseg.append((min(x1, x2), max(x1, x2),
                                             (y1 + y2) / 2))
                            elif abs(x2 - x1) < 0.7:
                                vseg.append(((x1 + x2) / 2,
                                             min(y1, y2), max(y1, y2)))
                        st["m"] = _tx(a[0], a[1], cm)
                    elif op == "re" and len(a) >= 4:
                        x, y = _tx(a[0], a[1], cm)
                        x2, y2 = _tx(a[0] + a[2], a[1] + a[3], cm)
                        hseg.append((min(x, x2), max(x, x2), y))
                        hseg.append((min(x, x2), max(x, x2), y2))
                        vseg.append((min(x, x2), min(y, y2), max(y, y2)))
                        vseg.append((max(x, x2), min(y, y2), max(y, y2)))
                    else:
                        st["m"] = None

                reader.pages[page_num - 1].extract_text(
                    visitor_operand_before=_vop)
        except Exception:
            hseg, vseg = [], []
    _PDF_PAGE_SEGS[key] = (hseg, vseg)
    return hseg, vseg


_PDF_SCHEM_ARROWS = {}

_ARROW_PIN_RE = re.compile(r"^(\d{1,2})/(\d{1,2})$")
_ARROW_REF_RE = re.compile(r"^/\d+\s*[.,]?\s*[A-Z]\d+$")
_ARROW_DEV_RE = re.compile(r"^-[A-Z]{1,4}\d+[A-Za-z']*$")
_ARROW_SIG_RE = re.compile(r"^\d{1,4}(?:_\d+)?[A-Za-z]?$")


def _page_arrow_entries(page):
    """Strzałki kierunku przepływu na referencjach pozaarkuszowych strony
    schematu E3. Strzałka to zamknięty trójkąt wektorowy (~5.7x11.3 pt)
    w osi przewodu, przy tekście '/<arkusz>.<strefa>'; jej wierzchołek
    wskazuje kierunek: NA aparat = zasilanie/wejście aparatu, OD aparatu
    = wyjście. Parowanie z pinem złącza po osi współrzędnych: trójkąt
    leży dokładnie w kolumnie/wierszu etykiety pinu 'n/N' (pitch ~11.3).
    Zwraca listę dict {device_name, pin, direction, ref_text, signal, x, y}."""
    triangles = []
    state = {"cur": []}

    def _tx(a0, a1, cm):
        return (a0 * cm[0] + a1 * cm[2] + cm[4],
                a0 * cm[1] + a1 * cm[3] + cm[5])

    def _vop(op, args, cm, tm):
        op = op.decode() if isinstance(op, bytes) else op
        try:
            a = [float(x) for x in args]
        except (TypeError, ValueError):
            a = []
        if op in ("m", "l") and len(a) >= 2:
            state["cur"].append(_tx(a[0], a[1], cm))
        elif op in ("f", "F", "f*", "S", "s", "B", "B*", "b", "b*", "n"):
            if op != "n" and state["cur"]:
                pts = state["cur"]
                if len(pts) in (3, 4):
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    w = max(xs) - min(xs)
                    h = max(ys) - min(ys)
                    if 2 < w < 12 and 5 < h < 18 and min(w, h) < max(w, h) * 0.75:
                        cx = (min(xs) + max(xs)) / 2
                        cy = (min(ys) + max(ys)) / 2
                        if h >= w:
                            # przewód pionowy: wierzchołek to punkt o skrajnym y
                            axis = "v"
                            n_min = ys.count(min(ys))
                            n_max = ys.count(max(ys))
                            apex = -1 if n_min == 1 and n_max > 1 else \
                                   +1 if n_max == 1 and n_min > 1 else 0
                        else:
                            axis = "h"
                            n_min = xs.count(min(xs))
                            n_max = xs.count(max(xs))
                            apex = -1 if n_min == 1 and n_max > 1 else \
                                   +1 if n_max == 1 and n_min > 1 else 0
                        if apex:
                            triangles.append({"x": cx, "y": cy, "axis": axis,
                                              "apex": apex})
            state["cur"] = []

    tokens = []

    def _vtxt(text, cm, tm, font, size):
        t = (text or "").strip()
        if not t:
            return
        x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
        y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
        tokens.append((x, y, t))

    try:
        page.extract_text(visitor_operand_before=_vop, visitor_text=_vtxt)
    except Exception:
        return []
    if not triangles:
        return []

    pins = []   # (x, y, pin_no, label)
    refs = []   # (x, y, tekst)
    devs = []   # (x, y, nazwa '-X4')
    sigs = []   # (x, y, numer)
    for x, y, t in tokens:
        m = _ARROW_PIN_RE.fullmatch(t)
        if m:
            pins.append((x, y, int(m.group(1)), t))
            continue
        if _ARROW_REF_RE.fullmatch(t):
            refs.append((x, y, t))
            continue
        if _ARROW_DEV_RE.fullmatch(t):
            devs.append((x, y, t))
            continue
        if _ARROW_SIG_RE.fullmatch(t):
            sigs.append((x, y, t))

    # klastry etykiet pinów: wiersze (przewody pionowe) i kolumny (poziome);
    # podział przy przerwie >25 pt albo restarcie numeracji
    def _clusters(axis):
        out = []
        if axis == "v":
            rows = {}
            for px, py, pn, lbl in pins:
                for ry in rows:
                    if abs(ry - py) < 4:
                        rows[ry].append((px, py, pn, lbl))
                        break
                else:
                    rows[py] = [(px, py, pn, lbl)]
            for ry, row in rows.items():
                row.sort(key=lambda p: p[0])
                cur = []
                for p in row:
                    if cur and (p[0] - cur[-1][0] > 25 or p[2] <= cur[-1][2]):
                        out.append(cur)
                        cur = []
                    cur.append(p)
                if cur:
                    out.append(cur)
        else:
            cols = {}
            for px, py, pn, lbl in pins:
                for cxk in cols:
                    if abs(cxk - px) < 4:
                        cols[cxk].append((px, py, pn, lbl))
                        break
                else:
                    cols[px] = [(px, py, pn, lbl)]
            for cxk, col in cols.items():
                col.sort(key=lambda p: p[1])
                cur = []
                for p in col:
                    if cur and (abs(p[1] - cur[-1][1]) > 25 or p[2] <= cur[-1][2]):
                        out.append(cur)
                        cur = []
                    cur.append(p)
                if cur:
                    out.append(cur)
        return out

    cl_v = _clusters("v")
    cl_h = _clusters("h")

    def _cluster_dev(cluster):
        # etykieta aparatu najbliżej początku grupy pinów (zwykle na lewo
        # od pinu 1/N, w pasie wiersza/kolumny)
        p0 = cluster[0]
        best, bestd = "", 1e9
        for dx, dy, dt in devs:
            d = ((dx - p0[0]) ** 2 + (dy - p0[1]) ** 2) ** 0.5
            if d < bestd:
                bestd, best = d, dt
        return best if bestd < 110 else ""

    out = []
    for tri in triangles:
        clusters = cl_v if tri["axis"] == "v" else cl_h
        hit = None
        for cl in clusters:
            for px, py, pn, lbl in cl:
                d = abs(px - tri["x"]) if tri["axis"] == "v" else abs(py - tri["y"])
                if d < 5.5:
                    hit = (cl, px, py, pn)
                    break
            if hit:
                break
        if not hit:
            continue
        cl, px, py, pn = hit
        # strona aparatu: znak (pozycja pinu - pozycja trójkąta) wzdłuż osi
        if tri["axis"] == "v":
            side = 1 if py > tri["y"] else -1
        else:
            side = 1 if px > tri["x"] else -1
        direction = "in" if tri["apex"] == side else "out"
        # referencja i sygnał najbliższe w osi
        ref = ""
        bestd = 1e9
        for rx, ry, rt in refs:
            d = ((rx - tri["x"]) ** 2 + (ry - tri["y"]) ** 2) ** 0.5
            if d < bestd:
                bestd, ref = d, rt
        if bestd > 60:
            ref = ""
        sig = ""
        bestd = 1e9
        for sx, sy, st in sigs:
            along = abs(sx - tri["x"]) if tri["axis"] == "v" else abs(sy - tri["y"])
            across = abs(sy - tri["y"]) if tri["axis"] == "v" else abs(sx - tri["x"])
            if along < 4 and across < bestd:
                bestd, sig = across, st
        if bestd > 400:
            sig = ""
        dev = _cluster_dev(cl)
        out.append({
            "device_name": dev,
            "device_clean": (dev or "").lstrip("-").upper(),
            "pin": str(pn),
            "direction": direction,
            "ref_text": ref,
            "signal": sig,
            "x": round(tri["x"], 2),
            "y": round(tri["y"], 2),
        })
    return out


def _pdf_schematic_arrowdirs(schem_id, filepath, file_mtime=None):
    """Kierunki przepływu (in/out względem aparatu) na pinach złączy,
    z geometrii strzałek referencji pozaarkuszowych schematu E3.
    Cache: pamięć procesu + tabela zuken_pdf_arrowdir (unieważniana po mtime)."""
    key = (schem_id, filepath)
    if key in _PDF_SCHEM_ARROWS:
        return _PDF_SCHEM_ARROWS[key]
    rows = None
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT page_number, device_clean, device_name, pin, direction,
                   ref_text, signal, x, y
            FROM zuken_pdf_arrowdir
            WHERE schematic_id = ? AND COALESCE(file_mtime, -1) = ?
              AND ver = 1;
        """, (schem_id, file_mtime if file_mtime is not None else -1))
        got = cur.fetchall()
        if got:
            rows = [{"page": r[0], "device_clean": r[1], "device_name": r[2],
                     "pin": r[3], "direction": r[4], "ref_text": r[5],
                     "signal": r[6], "x": r[7], "y": r[8]} for r in got]
    except sqlite3.OperationalError:
        rows = None
    if rows is None and pypdf is not None and filepath and os.path.exists(filepath):
        rows = []
        ok = True
        try:
            reader = _PDF_READERS.get(filepath)
            if reader is None:
                reader = pypdf.PdfReader(filepath)
                _PDF_READERS[filepath] = reader
            cur.execute("DELETE FROM zuken_pdf_arrowdir WHERE schematic_id = ?;",
                        (schem_id,))
            # strony bez referencji pozaarkuszowych i etykiet pinów nie
            # mają strzałek — pomijamy kosztowny przebieg wektorowy
            pages_needed = None
            try:
                pages_needed = {
                    r[0] for r in cur.execute(
                        "SELECT page_number, raw_text FROM zuken_pdf_sheets"
                        " WHERE schematic_id = ?;", (schem_id,))
                    if re.search(r"/\d+\s*[.,]\s*[A-Z]\d", r[1] or "")
                    and re.search(r"\d+/\d+", r[1] or "")}
            except sqlite3.OperationalError:
                pages_needed = None
            ins = []
            for idx, page in enumerate(reader.pages):
                if pages_needed is not None and (idx + 1) not in pages_needed:
                    continue
                for ent in _page_arrow_entries(page):
                    ent["page"] = idx + 1
                    rows.append(ent)
                    ins.append((schem_id, idx + 1, ent["device_clean"],
                                ent["device_name"], ent["pin"], ent["direction"],
                                ent["ref_text"], ent["signal"], ent["x"], ent["y"],
                                file_mtime))
            if ins:
                cur.executemany("""
                    INSERT INTO zuken_pdf_arrowdir
                        (schematic_id, page_number, device_clean, device_name,
                         pin, direction, ref_text, signal, x, y, file_mtime, ver)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1);
                """, ins)
            conn.commit()
        except Exception:
            ok = False
            try:
                conn.rollback()
            except Exception:
                pass
        if not ok:
            rows = []
    conn.close()
    _PDF_SCHEM_ARROWS[key] = rows or []
    return _PDF_SCHEM_ARROWS[key]


def _pdf_fuse_boxes(schem_id, filepath, page_num, file_mtime=None):
    """Pozycje bezpieczników w skrzynkach niewidoczne jako urządzenia
    w raporcie połączeń — wykrywane geometrycznie: poziome pasmo tokenów
    'xA' (prądy pod symbolami) + etykiety -X/-RT w kolumnach pod/nad.
    Zwraca [{'cells':[{cell,rating,out_dev,feed_label,x,y}], 'page':pg}]
    — nazwa skrzynki i sygnały dopinane później (tu tylko geometria)."""
    toks = _pdf_page_text_positions(schem_id, filepath, page_num, file_mtime)
    if not toks:
        return []
    lab_re = re.compile(r'-(?:FH|FR|F|RT|U|K|X|SP|RU)\d')
    rate_re = re.compile(r'\d{1,3}(?:[.,]\d+)?A$')
    # typowe wartości bezpieczników — odsiewa numery przewodów ('76A') i
    # numery katalogowe kończące się na 'A'
    _STD_AMPS = {1, 1.5, 2, 3, 4, 5, 6, 7.5, 8, 10, 15, 20, 25, 30, 40,
                 50, 60, 80, 100, 125, 150, 200, 250}
    devs, rates, marks, words = [], [], [], []
    for x, y, t in toks:
        if lab_re.match(t):
            devs.append((x, y, t))
        elif rate_re.fullmatch(t):
            if float(t[:-1].replace(',', '.')) in _STD_AMPS:
                rates.append((x, y, t))
        elif re.fullmatch(r'[A-Z]', t):
            marks.append((x, y, t))
        elif re.fullmatch(
                r'[A-Z][A-Z0-9_+#]{1,24}'
                r'( [A-Z][A-Z0-9_+#]{1,15}){0,3}|\d+', t):
            words.append((x, y, t))
    if len(rates) < 2:
        return []
    # pasmo prądów: klaster po y — symbole boxa mają prądy w jednym rzędzie
    bands = {}
    for x, y, t in rates:
        placed = False
        for by in bands:
            if abs(y - by) <= 4.0:
                bands[by].append((x, y, t)); placed = True; break
        if not placed:
            bands[y] = [(x, y, t)]
    boxes = []
    for by, band in bands.items():
        band.sort()
        # dwa boxy obok siebie w tym samym rzędzie — rozdziel po przerwie x
        groups = [[band[0]]]
        for tok in band[1:]:
            if tok[0] - groups[-1][-1][0] > 40:
                groups.append([])
            groups[-1].append(tok)
        for grp in groups:
            cells = []
            last_x = None
            for x, y, t in grp:
                if last_x is None or abs(x - last_x) >= 6:
                    last_x = x
                    cells.append({'cell': '', 'rating': t, 'out_dev': '',
                                  'out_desc': '', 'feed_label': '',
                                  'x': x, 'y': y})
            if not cells:
                continue
            y0 = cells[0]['y']
            # przypisanie kolumna->etykieta GLOBALNE (min-cost): sąsiednia
            # etykieta bywa bliższa niż własna (rating przesunięty w lewo
            # symbolu) — para X202/X203 wymaga unikalnego skojarzenia
            belows = [d for d in devs if 4 < y0 - d[1] <= 160
                      and any(abs(d[0] - c['x']) <= 25 for c in cells)]
            aboves = [d for d in devs if 4 < d[1] - y0 <= 160
                      and any(abs(d[0] - c['x']) <= 25 for c in cells)]
            for pool, dst in ((belows, 'out'), (aboves, 'feed')):
                edges = []
                for i, c in enumerate(cells):
                    for j, d in enumerate(pool):
                        dx = abs(d[0] - c['x'])
                        if dx <= 25:
                            edges.append((dx * 10
                                          + abs(d[1] - y0) * 0.01, i, j))
                for i, j in _min_cost_pairs(edges, len(cells),
                                            len(pool)).items():
                    c = cells[i]
                    d = pool[j]
                    if dst == 'out':
                        c['out_dev'], out_y = d[2], d[1]
                        near = [w for w in words
                                if abs(w[0] - c['x']) <= 18
                                and out_y - 70 < w[1] < out_y + 6
                                and not w[2].isdigit()]
                        c['out_desc'] = ' '.join(
                            w[2] for w in sorted(near, key=lambda w: -w[1]))
                    else:
                        c['feed_label'] = d[2]
            # komórka siatki: litera NAD kolumną + cyfra POD nią ('A1').
            # Dopasowanie pozycyjne: i-ta litera/cyfra po x -> i-ta
            # kolumna (okno odległości pudłuje przy przesuniętych znakach)
            x0 = cells[0]['x'] - 30
            x1 = cells[-1]['x'] + 30
            y0 = cells[0]['y']
            lm_all = sorted(m for m in marks
                            if x0 <= m[0] <= x1 and m[1] > y0 + 4)
            dm_all = sorted(w for w in words
                            if w[2].isdigit() and x0 <= w[0] <= x1
                            and 4 < y0 - w[1] <= 80)

            def _mark(pool, i, x):
                if len(pool) == len(cells):
                    return pool[i][2]
                near = [m for m in pool if abs(m[0] - x) <= 25]
                return min(near, key=lambda m: abs(m[0] - x))[2] \
                    if near else ''

            for i, c in enumerate(cells):
                c['cell'] = _mark(lm_all, i, c['x']) \
                            + _mark(dm_all, i, c['x'])
            # >=3 pozycje = box; gniazda -FH/-FR/-U to już modelowane
            # oprawki (nie pozycje "niewidzialnego" boxa)
            cells = [c for c in cells
                     if not re.match(r'-(?:FH|FR|F|U)\d', c['out_dev'] or "")]
            if len(cells) < 3:
                continue
            boxes.append({'cells': cells, 'page': page_num})
    return boxes


def _merge_runs_h(segs, tol):
    """Kolokwialne segmenty poziome (x0, x1, y) -> ciągłe biegi.
    Najpierw klaster po y, potem sklejanie zakresów x — inaczej segment
    z obcego pasma y wchłaniałby niezwiązane zakresy w jeden bieg."""
    out = []
    cl_y, cl_segs = 0.0, []

    def _flush():
        if not cl_segs:
            return
        run = None
        for a0, a1 in sorted(cl_segs):
            if run and a0 <= run[1] + tol:
                run[1] = max(run[1], a1)
            else:
                run = [a0, a1, cl_y]
                out.append(run)

    for x0, x1, y in sorted(segs, key=lambda s: s[2]):
        if cl_segs and abs(y - cl_y) <= tol:
            cl_y = (cl_y * len(cl_segs) + y) / (len(cl_segs) + 1)
            cl_segs.append((x0, x1))
        else:
            _flush()
            cl_y, cl_segs = y, [(x0, x1)]
    _flush()
    return [(r[0], r[1], r[2]) for r in out]


def _merge_runs_v(segs, tol):
    """Jak _merge_runs_h, dla pionów (x, y0, y1) — klaster po x."""
    out = []
    cl_x, cl_segs = 0.0, []

    def _flush():
        if not cl_segs:
            return
        run = None
        for a0, a1 in sorted(cl_segs):
            if run and a0 <= run[2] + tol:
                run[2] = max(run[2], a1)
            else:
                run = [cl_x, a0, a1]
                out.append(run)

    for x, y0, y1 in sorted(segs, key=lambda s: s[0]):
        if cl_segs and abs(x - cl_x) <= tol:
            cl_x = (cl_x * len(cl_segs) + x) / (len(cl_segs) + 1)
            cl_segs.append((y0, y1))
        else:
            _flush()
            cl_x, cl_segs = x, [(y0, y1)]
    _flush()
    return [(r[0], r[1], r[2]) for r in out]


_FUSE_BAT_RE = re.compile(r"BATTERY|AKUM|BATT", re.IGNORECASE)
_FUSE_RAILS_CACHE = {}


def _net_reaches_battery(adj, start, max_nodes=600):
    """Czy sieć przewodów węzła sięga krawędzi opisanej jako zasilanie
    z akumulatora ('BATTERY FUSE AUX', 'BATTERY-FUSE COMMS' itd.)."""
    if start not in adj:
        return False
    seen = {start}
    dq = deque([start])
    while dq and len(seen) <= max_nodes:
        n = dq.popleft()
        for nb, row in adj.get(n, {}).items():
            try:
                sig = f"{row['signal'] or ''} {row['signal_name'] or ''}"
            except (TypeError, KeyError, IndexError):
                sig = ""
            if _FUSE_BAT_RE.search(sig):
                return True
            if nb not in seen:
                seen.add(nb)
                dq.append(nb)
    return False


def _ps_fuse_schematic_row(cur, ps_code):
    """Schemat E3 projektu z symbolami -F (aktywny pierwszy). Samo
    is_active nie wystarcza — u Walii aktywna bywała karta katalogowa
    złącza (TE_C-171898...), przez co parowanie bezpieczników i szyny
    nie działały wcale. Fallback: najnowszy aktywny schemat."""
    row = None
    if ps_code:
        row = cur.execute("""
            SELECT id, filepath, file_mtime FROM (
                SELECT s.id, s.filepath, s.file_mtime, s.is_active,
                       (SELECT COUNT(*) FROM zuken_pdf_symbols y
                        WHERE y.schematic_id = s.id AND y.symbol_name LIKE '-F%') AS nf
                FROM zuken_pdf_schematics s
                WHERE s.ps_code = ? AND COALESCE(s.doc_kind, 'schematic') = 'schematic') fsq
            WHERE nf > 0
            ORDER BY (nf >= 20) DESC, is_active DESC, nf DESC, id DESC LIMIT 1;
        """, ((ps_code or "").upper(),)).fetchone()
        if not row:
            row = cur.execute("""
                SELECT id, filepath, file_mtime FROM zuken_pdf_schematics
                WHERE ps_code = ? AND is_active = 1
                  AND COALESCE(doc_kind, 'schematic') = 'schematic'
                ORDER BY id DESC LIMIT 1;
            """, ((ps_code or "").upper(),)).fetchone()
    if not row:
        row = cur.execute("""
            SELECT id, filepath, file_mtime FROM zuken_pdf_schematics
            WHERE is_active = 1 AND COALESCE(doc_kind, 'schematic') = 'schematic'
            ORDER BY id DESC LIMIT 1;
        """).fetchone()
    return row


def _ps_fuse_rails_raw(cur, conn_ids, ps_code, adj):
    """Elementy topikowe -F -> sloty uchwytów -U i szyny zbiorcze skrzynek.

    Raport okablowania wskazuje uchwyty Mega/MIDI jako jednopinowe
    urządzenia -U (wszystkie przewody podkręcone pod slot to jeden węzeł).
    Elementy topikowe (-F9, -F10) i wewnętrzna listwa zbiorcza nie są
    przewodami, więc w grafie nie występują. Parowanie elementu ze slotem
    odtwarzamy z geometrii schematu: etykieta -F nad zaciskiem -RT, który
    raport wiąże z danym -U (etykiety -U3..-U17 nie są drukowane; -U1/-U2
    bywają). Grupę na wspólnej szynie rozpoznajemy jako rząd >=3 elementów
    na tej samej wysokości strony (przerwa >120 pt dzieli podgrupy —
    np. rząd COMMS obok rzędu AUX na jednej listwie). Strony-zestawienia
    rysują wszystkie bezpieczniki w jednym rzędzie, więc elementy łączymy
    tylko gdy są razem w grupie na KAŻDEJ stronie, na której występują
    (sygnatura współwystępowania). Elementy z oprawkami -FH mają własne
    przewody w raporcie i nie potrzebują syntezy.

    Zwraca {'slots': {fuse_clean: [slot_dev...]},
            'groups': [{'feed': feed_elem_dev | '',
                        'members': [{'clean': 'F9', 'elem': '=BOX+TWR-F9',
                                     'slot': '=BOX+TWR-U9',
                                     'rating': '150A'}]}],
            'holders': {fuse_clean: holder_dev} — oprawka przewodowa -FH
            przypisana elementowi -F najbliższą etykietą; potrzebne, gdy
            holder_code z zestawu zgaduje numer (F20 -> FH1, nie FH20).
            'box_pins': {fuse_clean: (adev, (pinA, pinB))} — element -F<n>_BOX
            siedzi w skrzynce -A; gniazdo to jej piny nA/nB.
            'rated': {fuse_clean: dev} — element w raporcie z prądem
            w nazwie (-F8_3A).
            'terms': {fuse_clean: [dev,...]} — terminale -RT przy oprawce
            przezroczystej dla raportu (oprawka nie jest węzłem;
            końce jej przewodów są węzłami: F1 -> RT122+RT12).}"""
    row = _ps_fuse_schematic_row(cur, ps_code)
    key = ((ps_code or "").upper(), tuple(conn_ids or ()),
           row["id"] if row else 0,
           row["file_mtime"] if row else 0.0, len(adj or {}))
    if key in _FUSE_RAILS_CACHE:
        return _FUSE_RAILS_CACHE[key]
    out = {"slots": {}, "groups": [], "holders": {},
           "box_pins": {}, "rated": {}, "terms": {}, "bars": {}}
    if not (row and conn_ids):
        _FUSE_RAILS_CACHE[key] = out
        return out
    schem_id, schem_path, schem_mtime = row["id"], row["filepath"], row["file_mtime"]
    schem_path = resolve_kb_filepath(schem_path, heal_db=True)
    # pypdf potrzebny tylko gdy pozycje etykiet nie są zcache'owane w bazie —
    # _pdf_page_label_positions zwróci wtedy pustą listę i strona jest pomijana
    if not (schem_path and os.path.exists(schem_path)):
        _FUSE_RAILS_CACHE[key] = out
        return out

    # strony schematu z symbolami -F<n>
    fuse_pages = set()
    for pg, sname in cur.execute(
            "SELECT page_number, symbol_name FROM zuken_pdf_symbols"
            " WHERE schematic_id = ? AND symbol_name LIKE '-F%';",
            (schem_id,)):
        if re.fullmatch(r"-F\d+", sname or ""):
            fuse_pages.add(pg)
    if not fuse_pages:
        _FUSE_RAILS_CACHE[key] = out
        return out

    # powiązanie -U <-> -RT z raportu połączeń
    rt_to_u = {}
    ph = ",".join("?" for _ in conn_ids)
    for fd, td in cur.execute(
            f"SELECT from_device, to_device FROM zuken_connections"
            f" WHERE project_id IN ({ph});", conn_ids):
        for a, b in ((fd, td), (td, fd)):
            if a and b and re.fullmatch(r".*-U\d+", a) \
                    and re.fullmatch(r".*-RT\d+", b):
                rt_to_u.setdefault(clean_device_code(b) or "", set()).add(a)
    # brak par -U<->-RT nie wyklucza parowania -F -> -FH — przechodzimy dalej

    # elementy z zestawu PS (device_code + prąd do etykiet krawędzi)
    fuse_info = {}
    for fr in cur.execute(
            "SELECT device_code, device_clean, rating"
            " FROM zuken_ps_fuses WHERE ps_code = ? ORDER BY id",
            ((ps_code or "").upper(),)):
        fuse_info.setdefault(fr["device_clean"], []).append(
            (fr["device_code"] or "", (fr["rating"] or "").strip()))

    devs_by_clean = {}
    for (d, _p) in adj:
        devs_by_clean.setdefault(clean_device_code(d) or "", []).append(d)

    def _u_dev(usuffix, pref=""):
        cands = sorted(devs_by_clean.get(usuffix, ()), key=_natural_sort_key)
        for d in cands:
            if pref and d.startswith(pref):
                return d
        if pref and cands:
            # slot z obcego systemu (=CAB+BSI-U120 'Generic splice' dla
            # -F21 w =BOX+BF-U120) to inne urządzenie o tym samym numerze
            psys = pref.split("+")[0]
            cands = [d for d in cands if not d.startswith("=")
                     or d.split("+")[0].split("-")[0] == psys]
        if pref and "+" in pref and cands:
            # ten sam numer -U w innej lokalizacji tego samego systemu
            # (=BOX+ACT-U160 splice dla -F18 w =BOX+DPL) — to nie ten
            # slot; bez kandydata terminale odtworzy geometria
            ploc = "+" + pref.split("+", 1)[1].split("-")[0]
            cands = [d for d in cands
                     if ploc in d.split("-")[0] or "+" not in d.split("-")[0]]
        return cands[0] if cands else ""

    def _fh_dev(hsuffix, pref=""):
        # etykieta -FH<n> -> urządzenie raportu. Prefiks lokalizacji elementu
        # rozstrzyga remisy, ale wygrywa tylko jednoznaczny kandydat —
        # kilka oprawek o tym numerze w obcych lokalizacjach to zgadywanie.
        cands = sorted(set(devs_by_clean.get(hsuffix, ())),
                       key=_natural_sort_key)
        if not cands:
            return ""
        if pref:
            for d in cands:
                if d.startswith(pref):
                    return d
        return cands[0] if len(cands) == 1 else ""

    fuse_slot = {}   # fuse_clean -> {page: {slot_dev,...}} — decyduje
                     # najwcześniejsza strona (szczegółowa plansza skrzynki;
                     # strony-zestawienia mają inne offsety etykiet -RT)
    fuse_holder = {} # fuse_clean -> {page: holder_dev} — parowanie -F -> -FH
                     # z geometrii (oprawka przewodowa innego numeru niż
                     # element: F20 w FH1, F19 w FH15, F6 w FH15)
    fuse_terms = {}  # fuse_clean -> {page: [dev,...]} — terminale -RT przy
                     # oprawce/slocie nieobecnym w raporcie
    fuse_term_side = {}  # fuse_clean -> {page: {"up"|"dn": term_dev}} —
                     # strona geometrii własnego terminala (nad/pod -F)
    fuse_bars = {}   # fuse_clean -> {page: {term_dev: bar_info}} —
                     # terminal szyny-zwory łączącej pin z pinami
                     # sąsiednich -F; bar_info = {"side","pin","node",
                     # "label","taps","sibs"}
    fuse_pos = {}    # fuse_clean -> {page: (fx, fy)} — pozycja etykiety
                     # -F (klasyfikacja stron kołków slotu -U)
    page_groups = [] # [fuse_clean...] rzędy elementów per strona
    for pg in sorted(fuse_pages):
        items = _pdf_page_label_positions(schem_id, schem_path, pg, schem_mtime)
        if not items:
            continue
        holders = [(x, y, l) for x, y, l in items
                   if l.startswith("-FH") or re.fullmatch(r"-U\d+", l)]
        fuses = [(x, y, l) for x, y, l in items if re.fullmatch(r"-F\d+", l)]
        relays = [(x, y, l) for x, y, l in items if re.fullmatch(r"-RT\d+", l)]
        if not fuses:
            continue
        # -F -> drukowana etykieta -FH/-U (jak w _pdf_geometry_candidates)
        edges = []
        for fi, (fx, fy, fl) in enumerate(fuses):
            for hi, (hx, hy, hl) in enumerate(holders):
                d2 = (hx - fx) ** 2 + (hy - fy) ** 2
                lim = 140 if hl.startswith("-FH") else 90
                if d2 <= lim * lim:
                    edges.append((d2, fi, hi))
        assign = _min_cost_pairs(edges, len(fuses), len(holders))
        # -F bez oprawki obok: przewód schodzi pionowo do zacisku -RT,
        # który raport wiąże ze slotem -U
        edges_rt = []
        for fi, (fx, fy, fl) in enumerate(fuses):
            if fi in assign:
                continue
            for ri, (rx, ry, rl) in enumerate(relays):
                dx, dy = rx - fx, fy - ry
                if abs(dx) <= 40 and dy >= 20:
                    edges_rt.append((dx * dx + dy * dy, fi, ri))
        assign_rt = _min_cost_pairs(edges_rt, len(fuses), len(relays))
        members_pg = []
        unres = []     # indeksy -F bez oprawki/slotu w raporcie
        for fi, (fx, fy, fl) in enumerate(fuses):
            fc = fl[1:]
            fuse_pos.setdefault(fc, {}).setdefault(pg, (fx, fy))
            pref = ""
            for dev, _rt in fuse_info.get(fc, ()):
                pref = dev.rsplit("-", 1)[0] if "-" in dev else ""
                break
            slots = []
            found = False
            hi = assign.get(fi)
            if hi is not None and re.fullmatch(r"-U\d+", holders[hi][2]):
                ud = _u_dev(holders[hi][2].lstrip("-"), pref)
                if ud:
                    slots.append(ud)
                    found = True
            elif hi is not None and holders[hi][2].startswith("-FH"):
                hd = _fh_dev(holders[hi][2].lstrip("-"), pref)
                if hd:
                    fuse_holder.setdefault(fc, {}).setdefault(pg, hd)
                    found = True
            elif assign.get(fi) is None:
                ri = assign_rt.get(fi)
                if ri is not None:
                    for ud in sorted(rt_to_u.get(
                            relays[ri][2].lstrip("-"), ()),
                            key=_natural_sort_key):
                        slots.append(ud)
                    found = bool(slots)
            for sd in slots:
                fuse_slot.setdefault(fc, {}).setdefault(pg, set()).add(sd)
            if slots:
                members_pg.append((fx, fy, fc))
            if not found:
                unres.append((fi, fx, fy))
        # Oprawka/slot nieobecny w raporcie jest dla niego przezroczysty —
        # końce przewodów bezpiecznika to etykiety -RT nad i pod jego
        # kolumną (F1 -> RT122 nad + RT12 pod, F24 -> RT150 + RT145)
        if unres:
            e_up, e_dn = [], []
            for ui, (fi, fx, fy) in enumerate(unres):
                for ri, (rx, ry, rl) in enumerate(relays):
                    dx = rx - fx
                    if abs(dx) > 55:
                        continue
                    dy = ry - fy
                    if 15 <= dy <= 170:
                        e_dn.append((dx * dx + dy * dy, ui, ri))
                    elif -170 <= dy <= -15:
                        e_up.append((dx * dx + dy * dy, ui, ri))
            a_up = _min_cost_pairs(e_up, len(unres), len(relays))
            a_dn = _min_cost_pairs(e_dn, len(unres), len(relays))
            # zwora/mostek pinów między sąsiednimi -F (dwustanowiskowy
            # uchwyt -U147 łączy F9:1=F11:1, szyna F10:2=F41:2): na stronie
            # bez własnego terminala, w szerszym zasięgu kolumny
            # (|dx|<=80 — szyna wyjeżdża poza obrys bezpiecznika), leży
            # terminal zajęty przez inny -F na TEJ SAMEJ stronie — to
            # terminal wspólnej szyny, nie osobny przewód. Parę
            # zapamiętujemy dla OBU bezpieczników: tor prowadzimy przez
            # węzeł zwory, a sąsiad rysuje się jako odnoga.
            claimed = {}
            for _ui, _ri in a_up.items():
                claimed[_ri] = _ui
            for _ui, _ri in a_dn.items():
                claimed[_ri] = _ui
            rt_for_slot = set(assign_rt.values())
            bars_pg = {}   # unres-idx -> (relay-idx, winner-unres-idx, side)
            for ui, (fi, fx, fy) in enumerate(unres):
                for side, own, sgn in (("up", a_up, -1), ("dn", a_dn, 1)):
                    if ui in own:
                        continue
                    best = None
                    for ri, (rx, ry, rl) in enumerate(relays):
                        dx, dy = rx - fx, (ry - fy) * sgn
                        if not (15 <= dy <= 190) or abs(dx) > 80:
                            continue
                        wj = claimed.get(ri)
                        if wj is None or wj == ui or ri in rt_for_slot:
                            continue
                        d2 = dx * dx + dy * dy
                        if best is None or d2 < best[0]:
                            best = (d2, ri, wj, side)
                    if best:
                        bars_pg.setdefault(ui, best[1:])
            for ui, (fi, fx, fy) in enumerate(unres):
                fc = fuses[fi][2].lstrip("-")
                pref = ""
                for dev, _rt in fuse_info.get(fc, ()):
                    pref = dev.rsplit("-", 1)[0] if "-" in dev else ""
                    break
                devs = []
                side_devs = {}
                for sdir, ri in (("up", a_up.get(ui)),
                                 ("dn", a_dn.get(ui))):
                    if ri is None:
                        continue
                    d = _fh_dev(relays[ri][2].lstrip("-"), pref)
                    if d and d not in devs:
                        devs.append(d)
                        side_devs[sdir] = d
                if ui in bars_pg:
                    bri, wj, bside = bars_pg[ui]
                    bd = _fh_dev(relays[bri][2].lstrip("-"), pref)
                    if bd:
                        if bd not in devs:
                            devs.append(bd)
                        sib_fi = unres[wj][0]
                        sib_fc = fuses[sib_fi][2].lstrip("-")
                        sib_dev = next(
                            (dev for dev, _t in fuse_info.get(sib_fc, ())),
                            f"{pref}-{sib_fc}")
                        self_dev = next(
                            (dev for dev, _t in fuse_info.get(fc, ())),
                            f"{pref}-{fc}")
                        bpin = {"dn": "1", "up": "2"}.get(bside, "")
                        btag = "_".join(sorted((fc, sib_fc),
                                               key=_natural_sort_key))
                        bnode = f"{pref}-ZW{btag}" if pref else f"-ZW{btag}"
                        blbl = f"{fc}\u2194{sib_fc}"
                        fuse_bars.setdefault(fc, {}).setdefault(pg, {})[bd] = \
                            {"side": bside, "pin": bpin, "node": bnode,
                             "label": blbl, "taps": [bd],
                             "sibs": [(sib_dev, bpin)]}
                        fuse_bars.setdefault(sib_fc, {}).setdefault(pg, {}) \
                            [bd] = {"side": bside, "pin": bpin,
                                    "node": bnode, "label": blbl,
                                    "taps": [bd],
                                    "sibs": [(self_dev, bpin)]}
                if devs:
                    fuse_terms.setdefault(fc, {}).setdefault(pg, devs)
                    fuse_term_side.setdefault(fc, {}).setdefault(
                        pg, side_devs)
        # rzędy: ta sama wysokość ±15 pt; przerwa >120 pt w osi X dzieli
        members_pg.sort(key=lambda m: (m[1], m[0]))
        rows = []
        for m in members_pg:
            if rows and abs(m[1] - rows[-1][0][1]) <= 15:
                rows[-1].append(m)
            else:
                rows.append([m])
        for r in rows:
            r.sort(key=lambda m: m[0])
            cur_grp = [r[0]]
            for m in r[1:]:
                if m[0] - cur_grp[-1][0] > 120:
                    page_groups.append(cur_grp)
                    cur_grp = [m]
                else:
                    cur_grp.append(m)
            page_groups.append(cur_grp)

    # ── Narysowane szyny-zwory w skrzynkach (geometria wektorowa) ──
    # Szyna między pinami ogniw to poziomy odcinek/prostokąt leżący
    # ŚCIŚLE wewnątrz ścianek ogniw — ścianka biegnie przez nią dalej
    # (krawędź skrzynki jest końcem ścianek i odpada sama). Wykrywa też
    # zwory, przy których każdy bezpiecznik ma własny terminal — np.
    # szyna pinów 2 skrzynki BSI (F1-F4 + przelotka FH0, etykieta
    # 'Jumper', nota 'zworka MTA 0301226') albo prostokąt na pinach 2
    # F33-F36 — niewidoczne dla metody brakującego terminala. Ogniwo
    # bez elementu -F, ale z ciągłym pionem (zworka pionowa w oprawce
    # jak FH0) dokłada do węzła szyny OBA swoje terminale.
    # Zwory bywają w BOM jako artykuły 'BUS-BAR' przypięte do urządzeń
    # -U (np. =CAB+MOR-U146/U147 = AK 602 010 002 '2 WAY BUS-BAR',
    # -U210 = AK 602 010 300 '4 WAY BUS-BAR') — gdy etykieta -U leży
    # przy narysowanej szynie, podpinamy ją jako realne urządzenie.
    u_busbar = {}
    try:
        for r in cur.execute(
                "SELECT DISTINCT bd.device_clean, bd.device_code "
                "FROM zuken_bom_devices bd "
                "JOIN zuken_bom_items bi ON bi.id = bd.bom_item_id "
                "JOIN zuken_projects zp ON zp.id = bi.project_id "
                "WHERE zp.ps_codes LIKE ? "
                "AND (UPPER(bi.description) LIKE '%BUS%BAR%' "
                "     OR UPPER(bi.description) LIKE '%JUMPER%')",
                (f"%{ps_code}%",)):
            if re.fullmatch(r"U\d+", r["device_clean"] or ""):
                u_busbar.setdefault(r["device_clean"], r["device_code"])
    except Exception:
        pass
    for pg in sorted(fuse_pages):
        items = _pdf_page_label_positions(
            schem_id, schem_path, pg, schem_mtime)
        if not items:
            continue
        labs = sorted(
            (x, y, l) for x, y, l in items
            if re.fullmatch(r"-F\d+|-FH\d+", l))
        if len(labs) < 2:
            continue
        rts = [(x, y, l) for x, y, l in items
               if re.fullmatch(r"-RT\d+", l)]
        uls = [(x, y, l) for x, y, l in items
               if re.fullmatch(r"-U\d+", l)]
        h_seg, v_seg = _pdf_page_line_segments(schem_path, pg)
        if not h_seg or not v_seg:
            continue
        # rozstaw ogniw liczymy z etykiet -F (są w każdym ogniwie);
        # etykiety -FH stoją obok i zaniżałyby medianę o połowę
        fxs = sorted(l[0] for l in labs
                     if re.fullmatch(r"-F\d+", l[2]))
        xs = fxs if len(fxs) >= 3 else [l[0] for l in labs]
        gaps = sorted(b - a for a, b in zip(xs, xs[1:]) if b - a > 8)
        pitch = gaps[len(gaps) // 2] if gaps else 45.0
        tol = max(1.0, pitch * 0.03)
        hr = _merge_runs_h(h_seg, tol)
        vr = _merge_runs_v(v_seg, tol)
        # kolumny ogniw: -F i -FH jednego gniazda leżą niemal na tej
        # samej osi x
        cols = []   # [cx, n, flabel, fly, hlabel, hy]
        for x, y, l in labs:
            if cols and x - cols[-1][0] <= pitch * 0.42:
                c = cols[-1]
                c[0] = (c[0] * c[1] + x) / (c[1] + 1)
                c[1] += 1
                if l.startswith("-FH"):
                    c[4], c[5] = l, y
                else:
                    c[2], c[3] = l, y
            else:
                cols.append([x, 1,
                             "" if l.startswith("-FH") else l,
                             0.0 if l.startswith("-FH") else y,
                             l if l.startswith("-FH") else "",
                             y if l.startswith("-FH") else 0.0])

        def _cly(c):
            return c[3] if c[2] else c[5]

        cands = []   # (side, members, holder_labs) przed deduplikacją
        for x0, x1, by in hr:
            if x1 - x0 < pitch * 0.9:
                continue
            cov = []
            for ci, c in enumerate(cols):
                if x0 - pitch * 0.45 <= c[0] <= x1 + pitch * 0.45:
                    cov.append(ci)
            if len(cov) < 2:
                continue
            # ścianki ogniw = piony obejmujące etykietę z zapasem ~0.42
            # rozstawu; ich zakresy pionowe dają obrys skrzynki (mediana).
            # Przewód pinowy może być wyższy niż ścianka — odfiltrowuje
            # go dopasowanie zakresu do obrysu.
            wmrg = pitch * 0.42
            near_w = {}   # ci -> [v-runs]
            seen_w = set()
            cand_w = []
            for ci in cov:
                c = cols[ci]
                ly = _cly(c)
                near = [w for w in vr
                        if abs(w[0] - c[0]) <= pitch * 1.3
                        and w[1] <= ly - wmrg and w[2] >= ly + wmrg]
                near_w[ci] = near
                for w in near:
                    if w not in seen_w:
                        seen_w.add(w)
                        cand_w.append(w)
            if len(cand_w) < 2:
                continue
            # obrys skrzynki = dominujący zakres pionowy ścianek —
            # przewody pinowe mają inne, dowolne zakresy i przegrywają
            pair_w = {}
            for w in cand_w:
                k = (round(w[1], 1), round(w[2], 1))
                pair_w[k] = pair_w.get(k, 0) + 1
            box_top, box_bot = max(pair_w.items(), key=lambda kv: kv[1])[0]
            # tylko kolumny, których etykiety mieszczą się w obrysie —
            # obce rzędy wpadające w zasięg x odpadają
            cov = [ci for ci in cov
                   if box_top - 2 <= _cly(cols[ci]) <= box_bot + 2]
            if len(cov) < 2:
                continue
            # szyna leży ŚCIŚLE wewnątrz skrzynki — na krawędzi i poza nią
            # kończą się ścianki ogniw / zaczynają przewody
            if not (box_top + 1.5 < by < box_bot - 1.5):
                continue
            cell = {}
            for ci in cov:
                c = cols[ci]
                real = [w for w in near_w[ci]
                        if abs(w[1] - box_top) <= 4
                        and abs(w[2] - box_bot) <= 4] or near_w[ci]
                if c[2]:
                    lw = max((w for w in real if w[0] <= c[0] - 1),
                             key=lambda w: w[0], default=None)
                    rw = min((w for w in real if w[0] >= c[0] + 1),
                             key=lambda w: w[0], default=None)
                else:
                    # ogniwo-przelotka bez -F: pion zworki leży blisko
                    # środka i pasuje do obrysu — ścianki bierzemy
                    # zewnętrzne, żeby przelotka była wnętrzem ogniwa
                    lw = min((w for w in real if w[0] <= c[0] - 3),
                             key=lambda w: w[0], default=None)
                    rw = max((w for w in real if w[0] >= c[0] + 3),
                             key=lambda w: w[0], default=None)
                cell[ci] = (lw, rw)
            # krawędź skrzynki odpada: przy niej KOŃCZĄ się ścianki ogniw,
            # przy szynie biegną przez nią dalej — liczymy KONCE ścianek
            # dokładnie na tej wysokości względem przejść przez nią
            ends_at = crosses = 0
            for ci in cov:
                for w in cell[ci]:
                    if w is None:
                        continue
                    if min(abs(w[1] - by), abs(w[2] - by)) <= 1.5:
                        ends_at += 1
                    elif w[1] < by < w[2]:
                        crosses += 1
            if ends_at > crosses:
                continue
            # i co najmniej jedna ścianka ogniwa przecina ją w środku
            # zakresu x (potwierdzenie, że to nie zwykły przewód nad/pod)
            if not any(x0 + 1 < w[0] < x1 - 1
                       and w[1] + 1 < by < w[2] - 1
                       for ci in cov
                       for w in (cell[ci][0], cell[ci][1])
                       if w is not None):
                continue
            flys = [_cly(cols[ci]) for ci in cov if cols[ci][2]]
            if not flys:
                continue
            # strona szyny względem etykiet -F: poniżej etykiety = dn->1,
            # powyżej = up->2 (konwencja plansz ze zworkami pinowymi)
            if by < min(flys) - 2:
                side = "up"
            elif by > max(flys) + 2:
                side = "dn"
            else:
                continue
            members = []       # (fc, fdev, own_term)
            holder_labs = []   # etykiety -RT ogniw-przelotek (bez -F)
            for ci in cov:
                c = cols[ci]
                ly = _cly(c)
                lw, rw = cell[ci]
                lwx = lw[0] if lw is not None else c[0] - pitch * 0.6
                rwx = rw[0] if rw is not None else c[0] + pitch * 0.6
                # końcówka pina ogniwa musi dosięgać szyny w jej zasięgu
                # x i mieć przynajmniej 6 pt przewodu w którąś stronę —
                # zwykły "dotyk" krawędzią odrzuca test ścianek wyżej
                stub = any(
                    lwx + 2 < s[0] < rwx - 2
                    and x0 - 2 <= s[0] <= x1 + 2
                    and s[1] - 1.5 <= by <= s[2] + 1.5
                    and max(by - s[1], s[2] - by) >= 6
                    for s in vr)
                if not stub:
                    continue
                if c[2]:
                    fc = c[2].lstrip("-")
                    fdev = next(
                        (d for d, _t in fuse_info.get(fc, ())), "")
                    own = ((fuse_term_side.get(fc) or {}).get(pg) or {}
                           ).get(side) or ""
                    members.append((fc, fdev, own))
                else:
                    # ogniwo bez bezpiecznika — zworka pionowa w oprawce
                    ups = [r for r in rts
                           if lwx - 6 <= r[0] <= rwx + 6
                           and ly - 200 <= r[1] < ly - 8]
                    dns = [r for r in rts
                           if lwx - 6 <= r[0] <= rwx + 6
                           and ly + 8 < r[1] <= ly + 200]
                    if ups:
                        holder_labs.append(
                            max(ups, key=lambda r: r[1]))
                    if dns:
                        holder_labs.append(
                            min(dns, key=lambda r: r[1]))
            if len(members) < 2:
                continue
            cands.append((side, members, holder_labs, (x0, x1, by)))
        # obie krawędzie prostokąta zwory dają niemal ten sam zbiór ogniw
        # — podzbiór nadzbioru to ta sama szyna, bierzemy pełny
        uni = []
        for side, members, holder_labs, bar_bb in cands:
            ms = frozenset(m[0] for m in members)
            if any(side == s2
                   and ms < frozenset(m[0] for m in m2)
                   for s2, m2, _h2, _b2 in cands):
                continue
            uni.append((side, members, holder_labs, bar_bb))
        seen_bars = set()
        for side, members, holder_labs, bar_bb in uni:
            bk = (side, frozenset(m[0] for m in members))
            if bk in seen_bars:
                continue
            seen_bars.add(bk)
            if not any((fuse_term_side.get(m[0]) or {}).get(pg)
                       for m in members):
                continue  # szyna wśród bezpieczników slotowych modeluje
                          # mechanizm -SZYNA
            pref = next((m[1].rsplit("-", 1)[0] for m in members
                         if m[1] and "-" in m[1]), "")
            # najbliższa etykieta -U przy szynie = oprawka z artykułem
            # BUS-BAR w BOM (zwykłe uchwyty -U odpadają — nie są w mapie)
            holder = ""
            bx0, bx1, by = bar_bb
            best = pitch * 2.2
            for ux, uy, ul in uls:
                dev = u_busbar.get(ul.lstrip("-"))
                if not dev:
                    continue
                d = ((max(0.0, bx0 - ux, ux - bx1)) ** 2
                     + (uy - by) ** 2) ** 0.5
                if d < best:
                    best, holder = d, dev
            # odczepy szyny: własne terminale członków na tej stronie
            # + oba terminale ogniw-przelotek
            taps = []
            for fc, fdev, own in members:
                if own and own not in taps:
                    taps.append(own)
            for _rx, _ry, rl in holder_labs:
                td = _fh_dev(rl.lstrip("-"), pref)
                if td and td not in taps:
                    taps.append(td)
            if not taps:
                continue
            codes = sorted((m[0] for m in members),
                           key=_natural_sort_key)
            node = f"{pref}-ZW{'_'.join(codes)}"
            label = "\u2194".join(codes)
            pin = {"dn": "1", "up": "2"}[side]
            for fc, fdev, own in members:
                if not ((fuse_term_side.get(fc) or {}).get(pg)):
                    continue
                key = own or taps[0]
                if key not in fuse_terms[fc][pg]:
                    fuse_terms[fc][pg].append(key)
                fuse_bars.setdefault(fc, {}).setdefault(pg, {})[key] = {
                    "side": side, "pin": pin, "node": node,
                    "label": label, "holder": holder,
                    "taps": [key] + [t for t in taps if t != key],
                    "sibs": [(m[1], pin) for m in members
                             if m[0] != fc and m[1]]}

    # elementy są na jednej szynie, gdy współwystępują w grupie na każdej
    # stronie, na której którykolwiek z nich jest zgrupowany — identyczne
    # sygnatury (page -> klucz grupy) = ta sama szyna
    sig_map = {}
    for gi, g in enumerate(page_groups):
        if len(g) < 3:
            continue
        fs = frozenset(m[2] for m in g)
        for m in g:
            sig_map.setdefault(m[2], []).append((gi, fs))
    by_sig = {}
    for fc, sig in sig_map.items():
        by_sig.setdefault(tuple(sig), []).append(fc)
    merged = []
    for sig, fcs in by_sig.items():
        if len(fcs) >= 3:
            merged.append(sorted(fcs,
                                 key=lambda f: _natural_sort_key(f)))

    def _fuse_slot(fc):
        """Slot -U elementu — bierzemy parowanie z najwcześniejszej strony
        schematu (szczegółowa plansza ma poprawne offsety etykiet -RT)."""
        pgs = fuse_slot.get(fc) or {}
        if not pgs:
            return ""
        return sorted(pgs[min(pgs)], key=_natural_sort_key)[0]

    groups = []
    for fcs in merged:
        members = []
        for fc in fcs:
            slot = _fuse_slot(fc)
            if not slot:
                continue
            pref = slot.rsplit("-", 1)[0] if "-" in slot else ""
            edev = ""
            for dev, _rt in fuse_info.get(fc, ()):
                if not pref or dev.startswith(pref):
                    edev = dev
                    break
            if not edev and fuse_info.get(fc):
                edev = fuse_info[fc][0][0]
            if not edev:
                edev = f"{pref}-{fc}" if pref else f"-{fc}"
            rating = next((rt for d, rt in fuse_info.get(fc, ()) if d == edev),
                          fuse_info.get(fc, [("", "")])[0][1])
            members.append({"clean": fc, "elem": edev, "slot": slot,
                            "rating": rating})
        members = [m for m in members if (m["slot"], "") in adj]
        if len(members) < 2:
            continue
        # źródło szyny: slot, którego sieć przewodów sięga akumulatora
        feeds = [m["elem"] for m in members
                 if _net_reaches_battery(adj, (m["slot"], ""))]
        groups.append({"feed": feeds[0] if len(feeds) == 1 else "",
                       "members": members})
    out["groups"] = groups

    # ── Kołki jednopinowych slotów -U banków szynowych ──
    # Raport scala oba zaciski slotu Mega/MIDI w jeden pin '' — przez to
    # terminal zasilania szyny (RT111 FUSES FEED) i wyjścia (RT88)
    # siedzą na tym samym węźle i element nie ma dwóch nóżek. Stronę
    # rozstrzyga geometria: narysowana szyna (długi poziomy bieg przez
    # >=2 kolumny członków) wskazuje stronę zasilania; terminal po jej
    # stronie etykiety -F to kołek 'up', po przeciwnej 'dn'
    # (numeracja wg konwencji plansz: POD etykietą = pin 1, NAD = 2).
    u_split = {}
    rt_pos_by_pg = {}
    seg_by_pg = {}
    for g in groups:
        # strona rysunku banku = strona z największą liczbą członków
        # grupy (strony-zestawienia powielają rząd, ale plansza banku
        # ma wszystkie ogniwa i narysowaną szynę)
        mem_pos = {}
        for m in g["members"]:
            spgs = fuse_slot.get(m["clean"]) or {}
            for pg, pos in (fuse_pos.get(m["clean"]) or {}).items():
                if pg in spgs:
                    mem_pos.setdefault(pg, []).append(
                        (pos[0], pos[1], m))
        if not mem_pos:
            continue
        pg = max(mem_pos, key=lambda k: len(mem_pos[k]))
        pg_mems = mem_pos[pg]
        if len(pg_mems) < 2:
            continue
        if pg not in rt_pos_by_pg:
            rt_pos_by_pg[pg] = {
                l.lstrip("-"): (x, y)
                for x, y, l in _pdf_page_label_positions(
                    schem_id, schem_path, pg, schem_mtime)
                if re.fullmatch(r"-RT\d+", l or "")}
        if pg not in seg_by_pg:
            try:
                seg_by_pg[pg] = _pdf_page_line_segments(schem_path, pg)
            except Exception:
                seg_by_pg[pg] = ([], [])
        fys = sorted(p[1] for p in pg_mems)
        fy_med = fys[len(fys) // 2]
        # strona szyny: długi poziomy bieg przecinający >=2 kolumny
        # członków i leżący <=100 pt od rzędu etykiet -F
        rail_side = ""
        best = None
        for x0, x1, by in (seg_by_pg[pg][0] or []):
            cov = sum(1 for mx, _y2, _m2 in pg_mems
                      if x0 - 15 <= mx <= x1 + 15)
            if cov < 2 or abs(by - fy_med) > 100:
                continue
            side = "up" if by > fy_med + 2 else (
                "dn" if by < fy_med - 2 else "")
            if side and (best is None
                         or (cov, x1 - x0) > (best[0], best[1])):
                best = (cov, x1 - x0, side)
        if best:
            rail_side = best[2]
        if not rail_side:
            continue
        for fx, fy, m in pg_mems:
            slot = m["slot"]
            if slot in u_split:
                continue
            pins = {"1": [], "2": []}
            for (nd, _np), _row in (adj.get((slot, "")) or {}).items():
                cl = clean_device_code(nd) or ""
                if not re.fullmatch(r"RT\d+", cl):
                    continue
                rp = rt_pos_by_pg[pg].get(cl)
                if not rp or abs(rp[0] - fx) > 90:
                    continue
                side = "up" if rp[1] > fy_med else "dn"
                # POD etykietą = pin 1, NAD = pin 2
                pins["1" if side == "dn" else "2"].append(nd)
            if pins["1"] or pins["2"]:
                u_split[slot] = {
                    "pins": pins,
                    "rail_pin": {"dn": "1", "up": "2"}[rail_side]}
    out["u_split"] = u_split
    out["slots"] = {fc: sorted(fuse_slot[fc][min(fuse_slot[fc])],
                               key=_natural_sort_key)
                    for fc in fuse_slot}

    # ── Banki narysowane bez etykiet -F (np. =CAB F11-F15 na str. 1
    # sch.2 PS011871 — fabryczne bezpieczniki MAN, dolna szyna =
    # akumulator pojazdu bazowego): kotwicą jest łańcuch >=3 etykiet
    # -RT w sąsiednich kolumnach, z których każda jest zgłoszonym
    # terminalem innego jednopinowego slotu -U. Etykiety łańcucha =
    # strona wyjść (pin '1'); pozostałe scalone terminale slotu =
    # strona szyny (pin '2') — zgodnie z konwencją u_split.
    try:
        slot_to_fc = {}
        for _fc, _spgs in fuse_slot.items():
            for _ss in _spgs.values():
                for _sd in _ss:
                    slot_to_fc.setdefault(_sd, _fc)
        for pg in sorted(fuse_pages):
            items = _pdf_page_label_positions(
                schem_id, schem_path, pg, schem_mtime)
            if not items:
                continue
            # kandydaci: etykieta -RT -> urządzenie raportu, które jest
            # terminalem jednopinowego slotu -U
            cands = []   # (x, y, rt_dev, slot)
            for x, y, lab in items:
                if not re.fullmatch(r"-RT\d+", lab or ""):
                    continue
                for rtd in devs_by_clean.get(lab.lstrip("-"), ()):
                    for (nd, _np), _row in adj.get((rtd, "1"),
                                                 {}).items():
                        if re.fullmatch(r".*-U\d+", nd or "") \
                                and adj.get((nd, "")):
                            cands.append((x, y, rtd, nd))
                            break
            if len(cands) < 3:
                continue
            # kolumny: deduplikacja po x (ta sama kolumna bywa
            # etykietą wyjścia i odczepem szyny jak RT78/RT71)
            cands.sort(key=lambda c: (c[0], c[1]))
            col_groups = []
            for c in cands:
                if col_groups and abs(c[0] - col_groups[-1][-1][0]) <= 20:
                    col_groups[-1].append(c)
                else:
                    col_groups.append([c])
            # sekwencje sąsiednich kolumn (rozstaw ~45, okno 95)
            chains = []
            for cg in col_groups:
                cx = sum(c[0] for c in cg) / len(cg)
                if chains and abs(cx - chains[-1][-1][0]) <= 95:
                    chains[-1].append((cx, cg))
                else:
                    chains.append([(cx, cg)])
            for ch in chains:
                if len(ch) < 3:
                    continue
                ys = sorted(c[1] for _cx, cg in ch for c in cg)
                y_med = ys[len(ys) // 2]
                mems = []
                for _cx, cg in ch:
                    # w kolumnie wygrywa etykieta najbliższa medianie
                    # wysokości rzędu wyjść
                    c = min(cg, key=lambda c: abs(c[1] - y_med))
                    fc = slot_to_fc.get(c[3])
                    if not fc:
                        mems = []
                        break
                    mems.append((c[2], c[3], fc))
                if len(mems) < 3:
                    continue
                # kołki: etykieta łańcucha = pin '1' (wyjście),
                # pozostałe scalone terminale slotu = pin '2' (szyna)
                ch_slots = {sl for _rt, sl, _fc in mems}
                for rt_dev, sl, _fc in mems:
                    if sl in u_split:
                        continue
                    others = sorted(
                        (nd for (nd, _np) in adj.get((sl, ""), {})
                         if nd != rt_dev
                         and re.fullmatch(r"RT\d+",
                                          clean_device_code(nd) or "")),
                        key=_natural_sort_key)
                    u_split[sl] = {"pins": {"1": [rt_dev], "2": others},
                                   "rail_pin": "2"}
                # dokładamy członków tylko gdy łańcuch przecina
                # DOKŁADNIE JEDNĄ istniejącą grupę (rząd na stronie-
                # -zestawieniu może objąć kilka banków naraz — wtedy
                # nie wiadomo, do której dołączyć); zero → nowa grupa
                hit_groups = [g for g in groups
                              if any(m["slot"] in ch_slots
                                     for m in g["members"])]
                if len(hit_groups) > 1:
                    continue
                grp = hit_groups[0] if hit_groups else None
                have = {m["slot"] for m in grp["members"]} if grp \
                    else set()
                in_any = {m["slot"] for g in groups
                          for m in g["members"]}
                for rt_dev, sl, fc in mems:
                    if sl in have or sl in in_any:
                        continue
                    pref = sl.rsplit("-", 1)[0] if "-" in sl else ""
                    edev = ""
                    for dev, _rt in fuse_info.get(fc, ()):
                        if not pref or dev.startswith(pref):
                            edev = dev
                            break
                    if not edev and fuse_info.get(fc):
                        edev = fuse_info[fc][0][0]
                    if not edev:
                        edev = f"{pref}-{fc}" if pref else f"-{fc}"
                    rating = next(
                        (rt for d, rt in fuse_info.get(fc, ())
                         if d == edev),
                        fuse_info.get(fc, [("", "")])[0][1])
                    memb = {"clean": fc, "elem": edev, "slot": sl,
                            "rating": rating}
                    if grp:
                        grp["members"].append(memb)
                    else:
                        feeds = [edev] if _net_reaches_battery(
                            adj, (sl, "")) else []
                        groups.append({"feed": edev if feeds else "",
                                       "members": [memb]})
                if grp:
                    grp["members"].sort(
                        key=lambda m: _natural_sort_key(m["clean"]))
                    if not grp.get("feed"):
                        feeds = [m["elem"] for m in grp["members"]
                                 if _net_reaches_battery(
                                     adj, (m["slot"], ""))]
                        grp["feed"] = feeds[0] if len(feeds) == 1 else ""
    except Exception:
        pass
    out["u_split"] = u_split
    out["holders"] = {fc: fuse_holder[fc][min(fuse_holder[fc])]
                      for fc in fuse_holder}
    out["terms"] = {fc: fuse_terms[fc][min(fuse_terms[fc])]
                    for fc in fuse_terms}
    # zwory tylko ze strony, na której powstały terminale — strony-
    # zestawienia mają rozjeżdżające się etykiety i produkują złudne
    # pary (F13 na str. 56 łapało cudzy terminal RT1 spoza kolumny)
    out["bars"] = {}
    for fc, pgs in fuse_bars.items():
        pgs_t = fuse_terms.get(fc) or {}
        pg = min(pgs_t) if pgs_t else min(pgs)
        if pg in pgs:
            out["bars"][fc] = pgs[pg]

    # elementy -F<n>_BOX: skrzynka (np. Comms) to urządzenie -A<n>, a gniazdo
    # bezpiecznika jej piny nA/nB — E3 eksportuje zaciski gniazd jako piny
    # zespołu, osobne urządzenia -F<n>_BOX nie występują w raporcie
    box_pins = {}
    a_devs = {}
    for (ad, ap) in adj:
        if ad and re.fullmatch(r".*-A\d+", ad) \
                and re.fullmatch(r"\d+[AB]", ap or ""):
            a_devs.setdefault(ad, set()).add(ap)
    if a_devs and any(re.fullmatch(r"F\d+_BOX", fc or "")
                      for fc in fuse_info):
        # strony symboli -A<n> / -F<n>_BOX — remis skrzynek rozstrzyga
        # wspólna strona schematu
        a_pages, box_fuse_pages = {}, {}
        for pg, sname in cur.execute(
                "SELECT page_number, symbol_name FROM zuken_pdf_symbols"
                " WHERE schematic_id = ? AND (symbol_name LIKE '-A%'"
                " OR symbol_name LIKE '%_BOX');", (schem_id,)):
            if re.fullmatch(r"-A\d+", sname or ""):
                a_pages.setdefault(sname[1:], set()).add(pg)
            elif re.fullmatch(r"-F\d+_BOX", sname or ""):
                box_fuse_pages.setdefault(sname[1:], set()).add(pg)
        for fc in fuse_info:
            m = re.fullmatch(r"F(\d+)_BOX", fc or "")
            if not m:
                continue
            want = {m.group(1) + "A", m.group(1) + "B"}
            cands = [ad for ad, pins in a_devs.items() if want <= pins]
            if len(cands) > 1:
                fps = box_fuse_pages.get(fc, set())
                same = [ad for ad in cands
                        if a_pages.get(ad.rsplit("-", 1)[-1], set()) & fps]
                if same:
                    cands = same
            if cands:
                box_pins[fc] = (sorted(cands, key=_natural_sort_key)[0],
                                sorted(want))
    out["box_pins"] = box_pins

    # element w raporcie pod nazwą z doklejonym prądem: -F8_3A
    # (zestaw zna go jako -F8 3A; importer zgaduje -FH8, którego nie ma)
    rated = {}
    for fc, variants in fuse_info.items():
        if not re.fullmatch(r"F\d+", fc or ""):
            continue
        for dcode, rating in variants:
            rnorm = re.sub(r"[^0-9A-Z]", "", (rating or "").upper())
            if not rnorm:
                continue
            cands = sorted(set(devs_by_clean.get(f"{fc}_{rnorm}", ())),
                           key=_natural_sort_key)
            if len(cands) > 1:
                pref = dcode.rsplit("-", 1)[0] if dcode and "-" in dcode else ""
                cands = [d for d in cands if pref and d.startswith(pref)]
            if len(cands) == 1:
                rated[fc] = cands[0]
                break
    out["rated"] = rated
    _FUSE_RAILS_CACHE[key] = out
    return out


def _ps_fuse_rails(cur, conn_ids, ps_code, adj):
    """_ps_fuse_rails_raw + nakładka łatek (schema_audit).

    Łatki nakładane poza cache geometrii — działają też na projektach,
    dla których surowe rails nie powstają (brak stron z -F w schemacie)."""
    raw = _ps_fuse_rails_raw(cur, conn_ids, ps_code, adj)
    out = dict(raw)
    out["holders"] = dict(raw.get("holders") or {})
    out["bars"] = {fc: dict(b) for fc, b in (raw.get("bars") or {}).items()}

    fuse_info = {}
    try:
        for fr in cur.execute(
                "SELECT device_clean, device_code, rating"
                "  FROM zuken_ps_fuses WHERE ps_code = ? ORDER BY id",
                ((ps_code or "").upper(),)):
            fuse_info.setdefault(fr[0], []).append(
                (fr[1] or "", (fr[2] or "").strip()))
    except sqlite3.OperationalError:
        pass

    # łatki 'fuse_holder': ręczne powiązanie -F -> oprawka
    for _pid, _p in _active_patches(cur, ps_code, "fuse_holder"):
        _fc, _hd = (_p.get("fuse") or "").strip(), (_p.get("holder") or "").strip()
        if _fc and _hd:
            out["holders"][clean_device_code(_fc) or _fc] = _hd

    # łatki 'busbar': ręcznie zamodelowana zwora/szyna — syntetyczny węzeł
    # -ZW + odczepy na terminalach z łatki (fallback: wykryte 'terms')
    terms = raw.get("terms") or {}
    for _pid, _p in _active_patches(cur, ps_code, "busbar"):
        _mems = [m for m in (_p.get("members") or []) if isinstance(m, dict)]
        if len(_mems) < 2:
            continue
        _codes = [(clean_device_code(m.get("fuse") or "")
                   or (m.get("fuse") or "").strip()) for m in _mems]
        _pref = next(((m.get("dev") or m.get("term") or "").rsplit("-", 1)[0]
                      for m in _mems if (m.get("dev") or m.get("term") or "")
                      and "-" in (m.get("dev") or m.get("term"))), "")
        _node = _p.get("node") or f"{_pref}-ZW{'_'.join(_codes)}"
        _label = _p.get("label") or "\u2194".join(_codes)
        _holder = _p.get("holder") or ""

        def _mem_dev(_m2, _fc2):
            d = (_m2.get("dev") or "").strip()
            if not d:
                d = (fuse_info.get(_fc2) or [("", "")])[0][0]
            return d or (f"{_pref}-{_fc2}" if _pref else f"-{_fc2}")

        for _i, _m in enumerate(_mems):
            _fc = _codes[_i]
            if not _fc:
                continue
            _pin = str(_m.get("pin") or "1")
            _term = (_m.get("term") or "").strip() \
                or (terms.get(_fc) or [""])[0]
            if not _term:
                continue
            _taps = [_term] + [t for t in
                               ((m2.get("term") or "").strip() for m2 in _mems)
                               if t and t != _term]
            _sibs = [(_mem_dev(_m2, _codes[_j]),
                      str(_m2.get("pin") or "1"))
                     for _j, _m2 in enumerate(_mems) if _j != _i]
            out["bars"].setdefault(_fc, {})[_term] = {
                "side": "dn" if _pin == "1" else "up", "pin": _pin,
                "node": _node, "label": _label, "holder": _holder,
                "taps": _taps, "sibs": _sibs, "patch_id": _pid}
    return out


_BAT_STUDS_CACHE = {}
_BAT_GND_RE = re.compile(
    r"GND|GROUND|EARTH|\bMAS[AE]\b|\bPE\b|MINUS|NEGAT", re.IGNORECASE)
_MINUS_TOKS = {'-', '\u2212', '\u2013', '\u2014'}


_PDF_PAGE_CAPS = {}


def _pdf_page_capacity_tokens(filepath, page_num):
    """Pojemności baterii ('92Ah', '100 Ah') z pozycjami (x, y) — wspólny
    cache tokenów ich nie łapie (regex etykiet), a to jedyny sposób na
    pojemność akumulatora KFZ bez pozycji w BOM. Cache: pamięć procesu."""
    key = (filepath, page_num)
    if key in _PDF_PAGE_CAPS:
        return _PDF_PAGE_CAPS[key]
    items = []
    if pypdf is not None:
        try:
            reader = _PDF_READERS.get(filepath)
            if reader is None:
                reader = pypdf.PdfReader(filepath)
                _PDF_READERS[filepath] = reader
            if 1 <= page_num <= len(reader.pages):
                def _vis(text, cm, tm, font, size):
                    t = (text or "").strip()
                    if re.fullmatch(r"\d{1,4}\s?Ah", t, re.I):
                        items.append((tm[4] * cm[0] + tm[5] * cm[2] + cm[4],
                                      tm[4] * cm[1] + tm[5] * cm[3] + cm[5], t))
                reader.pages[page_num - 1].extract_text(visitor_text=_vis)
        except Exception:
            return items
    _PDF_PAGE_CAPS[key] = items
    return items


def _ps_battery_studs(cur, conn_ids, ps_code, adj):
    """Końcówki -RT przykręcone do biegunów akumulatora, odtworzone
    z geometrii schematu.

    Raport połączeń nie wiąże oczka ze szpilką baterii (wiersz z pustym
    kodem urządzenia i pinem '{4}'/'{5}'), więc końcówka wygląda na
    wiszącą. Na schemacie bieguny są znakami '+/-' w stałym rozstawie
    (~56 pt, minus po lewej) przy symbolu -G albo przy baterii bez
    etykiety (akumulator KFZ). Końcówkę -RT przypisujemy do baterii
    najbliższej parze biegunów; biegun '-' dla obwodów masowych
    (GND/PE/MASA w nazwie przewodu), '+' dla pozostałych. Dokładamy
    tylko oczka wiszące (stopień 1) albo masowe — końcówka z własnymi
    przewodami w obie strony nie jest szpilką baterii.

    Zwraca {rt_dev: (batt_dev, '+|−', label)}."""
    row = _ps_fuse_schematic_row(cur, ps_code)
    key = ((ps_code or "").upper(), tuple(conn_ids or ()),
           row["id"] if row else 0,
           row["file_mtime"] if row else 0.0, len(adj or {}))
    if key in _BAT_STUDS_CACHE:
        return _BAT_STUDS_CACHE[key]
    out = {}
    schem_path = resolve_kb_filepath(row["filepath"], heal_db=True) \
        if row else ""
    if not (row and conn_ids and adj and schem_path
            and os.path.exists(schem_path)):
        _BAT_STUDS_CACHE[key] = out
        return out
    schem_id, schem_mtime = row["id"], row["file_mtime"]

    g_pages = set()
    for pg, sname in cur.execute(
            "SELECT page_number, symbol_name FROM zuken_pdf_symbols"
            " WHERE schematic_id = ? AND symbol_name LIKE '-G%';",
            (schem_id,)):
        if re.fullmatch(r"-G\d+", sname or ""):
            g_pages.add(pg)
    if not g_pages:
        _BAT_STUDS_CACHE[key] = out
        return out

    def _row_sig(r):
        try:
            return f"{r['signal'] or ''} {r['signal_name'] or ''}"
        except Exception:
            return ""

    devs_by_clean = {}
    gnd_devs = set()
    for (d, _p), nbrs in adj.items():
        cl = clean_device_code(d) or ""
        devs_by_clean.setdefault(cl, set()).add(d)
        if cl.startswith("RT") and d not in gnd_devs \
                and any(_BAT_GND_RE.search(_row_sig(r))
                        for r in nbrs.values()):
            gnd_devs.add(d)

    _ci, _bi = _ps_project_ids(cur, ps_code)
    g_by_clean = {}
    if _bi:
        try:
            ph = ",".join("?" for _ in _bi)
            for dc, dcl in cur.execute(
                    f"SELECT DISTINCT d.device_code, d.device_clean"
                    f" FROM zuken_bom_devices d JOIN zuken_bom_items i"
                    f"  ON i.id = d.bom_item_id"
                    f" WHERE i.project_id IN ({ph});", list(_bi)):
                cl = dcl or clean_device_code(dc) or ""
                if re.fullmatch(r"G\d+", cl):
                    g_by_clean.setdefault(cl, set()).add(dc)
        except sqlite3.OperationalError:
            pass

    _PREF_RE = re.compile(r"(=[A-Z0-9]+)(\+[A-Z0-9]+)?-")

    def _pref_score(code, pool_map, tx, ty, lim):
        """Ile członów prefiksa =SYS+LOC kodu widać jako tokeny
        w promieniu lim od punktu (tx, ty)."""
        m = _PREF_RE.match(code or "")
        if not m:
            return 0
        return sum(
            1 for tok, pool in ((m.group(1), pool_map[0]),
                                (m.group(2), pool_map[1]))
            if tok and any(t2 == tok
                           and (x - tx) ** 2 + (y - ty) ** 2 <= lim * lim
                           for x, y, t2 in pool))

    aku_seq = 0
    for pg in sorted(g_pages):
        toks = _pdf_page_text_positions(schem_id, schem_path, pg,
                                        schem_mtime)
        if not toks:
            continue
        minuses = [(x, y) for x, y, t in toks if t in _MINUS_TOKS]
        pluses = [(x, y) for x, y, t in toks if t == '+']
        # para biegunów: '-' bezpośrednio po lewej '+', ta sama wysokość
        pairs = []
        for mx, my in minuses:
            best = None
            for px, py in pluses:
                dx, dy = px - mx, abs(py - my)
                if 8 <= dx <= 100 and dy <= 12 \
                        and (best is None or dx + dy < best[0]):
                    best = (dx + dy, px, py)
            if best:
                pairs.append({"minus": (mx, my),
                              "plus": (best[1], best[2])})
        if not pairs:
            continue
        glabels = [(x, y, t) for x, y, t in toks
                   if re.fullmatch(r"-G\d+", t or "")]
        rts = [(x, y, t) for x, y, t in toks
               if re.fullmatch(r"-RT\d+[A-Za-z']*", t or "")]
        syss = [(x, y, t) for x, y, t in toks
                if re.fullmatch(r"=[A-Z0-9]+", t or "")]
        locs = [(x, y, t) for x, y, t in toks
                if re.fullmatch(r"\+[A-Z0-9]+", t or "")]
        caps = [(x, y, t) for x, y, t in toks
                if re.fullmatch(r"[A-Z][A-Z0-9_+#]{2,24}", t or "")]
        pool_map = (syss, locs)

        # etykieta -G należy do jednej baterii — przydział globalny
        # min-cost (KFZ bez własnej etykiety "pożyczał" -G3 sąsiada)
        _g_edges = []
        for _pi, _pr in enumerate(pairs):
            _cx = (_pr["minus"][0] + _pr["plus"][0]) / 2.0
            for _gi, (_gx, _gy, _gt) in enumerate(glabels):
                _d2 = (_gx - _cx) ** 2 + (_gy - _pr["minus"][1]) ** 2
                if _d2 <= 200 ** 2:
                    _g_edges.append((_d2, _pi, _gi))
        lab_assign = _min_cost_pairs(_g_edges, len(pairs), len(glabels))
        for _pi, pr in enumerate(pairs):
            (mx, my), (px, py) = pr["minus"], pr["plus"]
            cx = (mx + px) / 2.0
            gi = lab_assign.get(_pi)
            bg = (0, glabels[gi][2], glabels[gi][0], glabels[gi][1]) \
                if gi is not None else None
            if bg:
                gc = bg[1].lstrip("-")
                cands = sorted(g_by_clean.get(gc) or ())
                bdev = max(cands, key=lambda c: _pref_score(
                    c, pool_map, bg[2], bg[3], 300)) if cands else bg[1]
                blabel = gc
            else:
                # bateria bez etykiety -G (np. akumulator KFZ): kod z
                # najbliższych tokenów =SYS/+LOC, nazwa z tekstu CAPS.
                # Tylko tokeny POD biegunami (w obrysie baterii) — nad
                # nimi leżą etykiety przewodów i lokalizacji końcówek.
                es = min((((sx - cx) ** 2 + (sy - my) ** 2, st)
                          for sx, sy, st in syss if sy <= my + 30),
                         default=None)
                el = min((((lx - cx) ** 2 + (ly - my) ** 2, lt)
                          for lx, ly, lt in locs if ly <= my + 30),
                         default=None)
                loc = ((es[1] if es and es[0] <= 250 ** 2 else "")
                       + (el[1] if el and el[0] <= 250 ** 2 else ""))
                bc = min((((wx - cx) ** 2 + (wy - my) ** 2, wt)
                          for wx, wy, wt in caps if wy <= my + 30
                          and not wt.startswith(("VA0", "ELE", "GN"))),
                         default=None)
                tag = (" " + bc[1]) if bc and bc[0] <= 150 ** 2 else ""
                # pojemnosc z symbolu ('92Ah') — token pod biegunami
                ah = min((((wx - cx) ** 2 + (wy - my) ** 2, wt)
                          for wx, wy, wt in _pdf_page_capacity_tokens(
                              schem_path, pg) if wy <= my + 30),
                         default=None)
                if ah and ah[0] <= 200 ** 2:
                    tag += " " + ah[1].replace(" ", "")
                aku_seq += 1
                bdev = f"{loc}-AKU{aku_seq}" if loc else f"-AKU{aku_seq}"
                blabel = "AKU" + tag
            pr["dev"], pr["label"] = bdev, blabel

        for rx, ry, rt in rts:
            hit = None
            for pr in pairs:
                d2 = min((rx - pr["minus"][0]) ** 2
                         + (ry - pr["minus"][1]) ** 2,
                         (rx - pr["plus"][0]) ** 2
                         + (ry - pr["plus"][1]) ** 2)
                if d2 <= 230 ** 2 and (hit is None or d2 < hit[0]):
                    hit = (d2, pr)
            if not hit:
                continue
            cl = rt.lstrip("-").rstrip("'")
            cands = sorted(devs_by_clean.get(cl) or ())
            if not cands:
                continue
            rdev = max(cands, key=lambda c: _pref_score(
                c, pool_map, rx, ry, 220))
            nodes = [nd for nd in adj if nd[0] == rdev]
            if not nodes:
                continue
            gnd = rdev in gnd_devs
            dangling = all(len(adj.get(nd, {})) <= 1 for nd in nodes)
            if not (dangling or gnd):
                continue
            pol = '-' if gnd else '+'
            out.setdefault(rdev, (hit[1]["dev"], pol, hit[1]["label"]))
    _BAT_STUDS_CACHE[key] = out
    return out


_BLOCK_DESC_RE = re.compile(
    r"^\s*(blok|block|klemmblock|verteilerblock)\b", re.IGNORECASE)


def is_block_desc(desc):
    """Blok przyłączeniowy/masowy (BOM: 'Blok podłączenia 2xM8') — zwora:
    wszystkie przewody dochodzące do bloku są jednym węzłem (splice)."""
    return bool(_BLOCK_DESC_RE.match(desc or ""))


def _ps_block_devices(cur, bom_ids):
    """{device_code: opis} aparatów-bloków z BOM projektów PS."""
    out = {}
    if not bom_ids:
        return out
    try:
        ph = ",".join("?" for _ in bom_ids)
        for dc, desc in cur.execute(
                "SELECT DISTINCT d.device_code, i.description"
                " FROM zuken_bom_devices d JOIN zuken_bom_items i"
                f"  ON i.id = d.bom_item_id WHERE i.project_id IN ({ph})"
                " ORDER BY 1, 2;",
                list(bom_ids)):
            if dc and is_block_desc(desc):
                out[dc] = desc
    except sqlite3.OperationalError:
        pass
    return out


_BLOCK_STUDS_CACHE = {}


def _pdf_page_boxes(filepath, page_num):
    """Prostokąty strony (pary poziomych odcinków o tym samym zasięgu x
    + pionowe ścianki): [(x1, y1, x2, y2)], współrzędne PDF (y w górę)."""
    hseg, vseg = _pdf_page_line_segments(filepath, page_num)
    by_x = {}
    for a, b, y in hseg:
        if b - a >= 30:
            by_x.setdefault((round(a), round(b)), []).append(y)
    boxes = []
    for (xa, xb), ys in by_x.items():
        ys = sorted(set(round(y, 1) for y in ys))
        for i in range(len(ys)):
            for j in range(i + 1, len(ys)):
                y1, y2 = ys[i], ys[j]
                if y2 - y1 < 15:
                    continue
                if all(any(abs(vx - x) <= 2 and vy1 <= y1 + 2
                           and vy2 >= y2 - 2 for vx, vy1, vy2 in vseg)
                       for x in (xa, xb)):
                    boxes.append((xa, y1, xb, y2))
    return boxes


def _ps_block_studs(cur, conn_ids, ps_code, adj):
    """Końcówki -RT przykręcone do bloków przyłączeniowych (BOM: 'Blok
    podłączenia'), odtworzone z geometrii schematu: etykieta bloku leży
    w obrysie (prostokąt), końcówki -RT tuż pod/nad jego krawędzią w
    zasięgu x obrysu. Raport nie wiąże oczka z blokiem, więc końcówka
    wygląda na wiszącą. Dokładamy tylko oczka wiszące (stopień 1).

    Zwraca {rt_dev: (block_dev, '', label)}."""
    row = _ps_fuse_schematic_row(cur, ps_code)
    key = ((ps_code or "").upper(), tuple(conn_ids or ()),
           row["id"] if row else 0,
           row["file_mtime"] if row else 0.0, len(adj or {}))
    if key in _BLOCK_STUDS_CACHE:
        return _BLOCK_STUDS_CACHE[key]
    out = {}
    schem_path = resolve_kb_filepath(row["filepath"], heal_db=True) \
        if row else ""
    _bci, _bbi = _ps_project_ids(cur, ps_code)
    blocks = _ps_block_devices(cur, _bbi)
    if not (row and adj and blocks and schem_path
            and os.path.exists(schem_path)):
        _BLOCK_STUDS_CACHE[key] = out
        return out
    schem_id, schem_mtime = row["id"], row["file_mtime"]
    blk_by_clean = {}
    for bd in blocks:
        blk_by_clean.setdefault(clean_device_code(bd) or bd, set()).add(bd)
    pages = set()
    for pg, sc in cur.execute(
            "SELECT page_number, symbol_clean FROM zuken_pdf_symbols"
            " WHERE schematic_id = ?;", (schem_id,)):
        if (sc or "") in blk_by_clean:
            pages.add(pg)
    devs_by_clean = {}
    for (d, _p) in adj:
        devs_by_clean.setdefault(clean_device_code(d) or "", set()).add(d)
    _PREF = re.compile(r"(=[A-Z0-9]+)(\+[A-Z0-9]+)?-")

    def _score(code, pools, tx, ty, lim):
        m = _PREF.match(code or "")
        if not m:
            return 0
        return sum(1 for tok, pool in zip((m.group(1), m.group(2)), pools)
                   if tok and any(t2 == tok and (x - tx) ** 2
                                  + (y - ty) ** 2 <= lim * lim
                                  for x, y, t2 in pool))

    for pg in sorted(pages):
        toks = _pdf_page_text_positions(schem_id, schem_path, pg,
                                        schem_mtime)
        if not toks:
            continue
        boxes = _pdf_page_boxes(schem_path, pg)
        syss = [(x, y, t) for x, y, t in toks
                if re.fullmatch(r"=[A-Z0-9]+", t or "")]
        locs = [(x, y, t) for x, y, t in toks
                if re.fullmatch(r"\+[A-Z0-9]+", t or "")]
        pools = (syss, locs)
        rts = [(x, y, t) for x, y, t in toks
               if re.fullmatch(r"-RT\d+[A-Za-z']*", t or "")]
        placed = []   # (box, block_dev, clean)
        for lx, ly, lt in toks:
            cl = (lt or "").lstrip("-")
            if not lt.startswith("-") or cl not in blk_by_clean:
                continue
            inside = [b for b in boxes
                      if b[0] <= lx <= b[2] and b[1] <= ly <= b[3]]
            if not inside:
                continue
            box = min(inside, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
            if (box[2] - box[0]) * (box[3] - box[1]) > 400000:
                continue
            bdev = max(sorted(blk_by_clean[cl]), key=lambda c: _score(
                c, pools, lx, ly, 300))
            placed.append((box, bdev, cl))
        for rx, ry, rt in rts:
            hit = None
            for box, bdev, cl in placed:
                if not (box[0] <= rx <= box[2]):
                    continue
                dist = (box[1] - ry) if ry < box[1] else (
                    (ry - box[3]) if ry > box[3] else None)
                if dist is None or dist > 90:
                    continue
                if hit is None or dist < hit[0]:
                    hit = (dist, bdev, cl)
            if not hit:
                continue
            cands = sorted(devs_by_clean.get(rt.lstrip("-").rstrip("'"))
                           or ())
            if not cands:
                continue
            rdev = max(cands, key=lambda c: _score(c, pools, rx, ry, 220))
            nodes = [nd for nd in adj if nd[0] == rdev]
            if not nodes or not all(len(adj.get(nd, {})) <= 1
                                    for nd in nodes):
                continue
            out.setdefault(rdev, (hit[1], "", hit[2]))
    _BLOCK_STUDS_CACHE[key] = out
    return out


_DEV_STUDS_CACHE = {}
_STUD_HDR_RE = re.compile(
    r"^(POSITIVE|NEGATIVE|PE/EARTH|EARTH|GROUND|NEUTRAL)$")
_STUD_DEV_RE = re.compile(r"-(A|S|Q|M|B|H|P|N|T)\d+$")
_STUD_DEV_CLEAN_RE = re.compile(r"^(A|S|Q|M|B|H|P|N|T)\d+$")
_STUD_MINUS_RE = re.compile(
    r"NEG|MINUS|EARTH|GROUND|NEUTRAL|\bPE\b|GND|MAS[AE]", re.IGNORECASE)


def _ps_device_studs(cur, conn_ids, ps_code, adj):
    """Oczka -RT na nazwanych szpilkach aparatów (inwerter A9: kolumny
    POSITIVE / NEGATIVE / PE-EARTH nad zaciskami M8), odtworzone z
    geometrii schematu — jak _ps_battery_studs, ale biegunem jest tu
    etykieta kolumny.

    Nagłówek szpilki to token POSITIVE/NEGATIVE/PE-EARTH/EARTH/GROUND/
    NEUTRAL; końcówkę -RT przypisujemy do kolumny nagłówka (|dx|<=45,
    odległość pionowa <=220). Przy niejednoznaczności rozstrzyga nazwa
    obwodu końcówki (GND/PE -> biegun minusowy/ochronny). Urządzenie =
    najbliższa etykieta aparatu -(A|S|Q|M|B|H|P|N|T) w promieniu 350 pt
    od nagłówka; kod z BOM rozstrzygany prefiksem =SYS/+LOC jak w
    _ps_battery_studs. Dokładamy tylko oczka wiszące (stopień 1).

    Zwraca {rt_dev: (dev, pin_name, label)} — pin_name to tekst
    nagłówka ('POSITIVE', 'PE/EARTH', ...)."""
    row = _ps_fuse_schematic_row(cur, ps_code)
    key = ((ps_code or "").upper(), tuple(conn_ids or ()),
           row["id"] if row else 0,
           row["file_mtime"] if row else 0.0, len(adj or {}))
    if key in _DEV_STUDS_CACHE:
        return _DEV_STUDS_CACHE[key]
    out = {}
    schem_path = resolve_kb_filepath(row["filepath"], heal_db=True) \
        if row else ""
    if not (row and conn_ids and adj and schem_path
            and os.path.exists(schem_path)):
        _DEV_STUDS_CACHE[key] = out
        return out
    schem_id, schem_mtime = row["id"], row["file_mtime"]

    # strony z etykietą aparatu i przynajmniej jednym -RT
    app_pages, rt_pages = set(), set()
    for pg, sc in cur.execute(
            "SELECT page_number, symbol_clean FROM zuken_pdf_symbols"
            " WHERE schematic_id = ?;", (schem_id,)):
        sc = sc or ""
        if _STUD_DEV_CLEAN_RE.match(sc):
            app_pages.add(pg)
        elif re.match(r"RT\d", sc):
            rt_pages.add(pg)
    pages = sorted(app_pages & rt_pages)
    if not pages:
        _DEV_STUDS_CACHE[key] = out
        return out

    devs_by_clean = {}
    sig_by_dev = {}
    for (d, _p), nbrs in adj.items():
        cl = clean_device_code(d) or ""
        devs_by_clean.setdefault(cl, set()).add(d)
        if cl.startswith("RT") and d not in sig_by_dev:
            sig_by_dev[d] = " ".join(
                f"{(r['signal'] or '')} {(r['signal_name'] or '')}"
                if isinstance(r, dict) else "" for r in nbrs.values())

    _ci, _bi = _ps_project_ids(cur, ps_code)
    app_by_clean = {}
    if _bi:
        try:
            ph = ",".join("?" for _ in _bi)
            for dc, dcl in cur.execute(
                    f"SELECT DISTINCT d.device_code, d.device_clean"
                    f" FROM zuken_bom_devices d JOIN zuken_bom_items i"
                    f"  ON i.id = d.bom_item_id"
                    f" WHERE i.project_id IN ({ph});", list(_bi)):
                cl = dcl or clean_device_code(dc) or ""
                if _STUD_DEV_CLEAN_RE.match(cl):
                    app_by_clean.setdefault(cl, set()).add(dc)
        except sqlite3.OperationalError:
            pass

    _PREF_RE2 = re.compile(r"(=[A-Z0-9]+)(\+[A-Z0-9]+)?-")

    def _pref_score(code, syss, locs, tx, ty, lim):
        m = _PREF_RE2.match(code or "")
        if not m:
            return 0
        return sum(
            1 for tok, pool in ((m.group(1), syss), (m.group(2), locs))
            if tok and any(t2 == tok
                           and (x - tx) ** 2 + (y - ty) ** 2 <= lim * lim
                           for x, y, t2 in pool))

    for pg in pages:
        toks = _pdf_page_text_positions(schem_id, schem_path, pg,
                                        schem_mtime)
        if not toks:
            continue
        hdrs = [(x, y, t) for x, y, t in toks if _STUD_HDR_RE.fullmatch(t)]
        if not hdrs:
            continue
        devlabs = [(x, y, t) for x, y, t in toks
                   if _STUD_DEV_RE.fullmatch(t)]
        rts = [(x, y, t) for x, y, t in toks
               if re.fullmatch(r"-RT\d+[A-Za-z']*", t or "")]
        syss = [(x, y, t) for x, y, t in toks
                if re.fullmatch(r"=[A-Z0-9]+", t or "")]
        locs = [(x, y, t) for x, y, t in toks
                if re.fullmatch(r"\+[A-Z0-9]+", t or "")]

        for rx, ry, rt in rts:
            cands = [(abs(hx - rx) * 100 + abs(hy - ry), hx, hy, ht)
                     for hx, hy, ht in hdrs
                     if abs(hx - rx) <= 45 and 8 <= abs(hy - ry) <= 220]
            if not cands:
                continue
            cands.sort()
            hdr = None
            if len(cands) == 1 or cands[0][0] + 400 < cands[1][0]:
                hdr = cands[0]
            else:
                # remis kolumn — rozstrzyga biegunowość obwodu końcówki
                cl = rt.lstrip("-").rstrip("'")
                rcands = sorted(devs_by_clean.get(cl) or ())
                rdev0 = rcands[0] if rcands else ""
                minus = _STUD_MINUS_RE.search(sig_by_dev.get(rdev0) or "")
                want = [_STUD_MINUS_RE.search(h[3]) for h in cands]
                pick = [h for h, m in zip(cands, want) if bool(m) == bool(minus)]
                if len(pick) == 1:
                    hdr = pick[0]
            if not hdr:
                continue
            _dc, hx, hy, pin_name = hdr
            # urządzenie: najbliższa etykieta aparatu od nagłówka
            lab = min((((dx - hx) ** 2 + (dy - hy) ** 2, lt, dx, dy)
                       for dx, dy, lt in devlabs), default=None)
            if not lab or lab[0] > 350 ** 2:
                continue
            aclean = lab[1].lstrip("-")
            acands = sorted(app_by_clean.get(aclean) or ())
            adev = max(acands, key=lambda c: _pref_score(
                c, syss, locs, lab[2], lab[3], 300)) if acands else lab[1]
            cl = rt.lstrip("-").rstrip("'")
            cands2 = sorted(devs_by_clean.get(cl) or ())
            if not cands2:
                continue
            rdev = max(cands2, key=lambda c: _pref_score(
                c, syss, locs, rx, ry, 220))
            nodes = [nd for nd in adj if nd[0] == rdev]
            if not nodes or not all(len(adj.get(nd, {})) <= 1
                                    for nd in nodes):
                continue
            label = f"{aclean} {pin_name}"
            out.setdefault(rdev, (adev, pin_name, label))
    _DEV_STUDS_CACHE[key] = out
    return out


_WIRE_LBL_CACHE = {}


def _ps_wire_label_nodes(cur, conn_ids, ps_code, adj):
    """Numery przewodów napisane przy etykietach -RT na schemacie,
    a brakujące w raporcie E3 (np. '34163' nad -RT3 i w kolumnie
    szpilki -RT111 — fizyczny przewód RT3↔szyna F9).

    Zwraca {wire_no: {(dev, pin)}} — węzły końców przewodu. Etykieta
    -RT rozwiązywana jest do wszystkich urządzeń raportu o tym clean;
    pin z istniejących węzłów adjacency."""
    row = _ps_fuse_schematic_row(cur, ps_code)
    key = ((ps_code or "").upper(), tuple(conn_ids or ()),
           row["id"] if row else 0,
           row["file_mtime"] if row else 0.0, len(adj or {}))
    if key in _WIRE_LBL_CACHE:
        return _WIRE_LBL_CACHE[key]
    out = {}
    schem_path = resolve_kb_filepath(row["filepath"], heal_db=True) \
        if row else ""
    if not (row and conn_ids and adj and schem_path
            and os.path.exists(schem_path)):
        _WIRE_LBL_CACHE[key] = out
        return out
    rt_devs = {}
    for (d, p) in adj:
        cl = clean_device_code(d) or ""
        if re.fullmatch(r"RT\d+", cl):
            rt_devs.setdefault(cl, []).append((d, p))
    if not rt_devs:
        _WIRE_LBL_CACHE[key] = out
        return out
    tr = cur.execute(
        "SELECT total_pages FROM zuken_pdf_schematics WHERE id = ?",
        (row["id"],)).fetchone()
    total = int(tr[0] or 0) if tr else 0
    for pg in range(1, total + 1):
        try:
            toks = _pdf_page_text_positions(
                row["id"], schem_path, pg, row["file_mtime"])
        except Exception:
            continue
        if not toks:
            continue
        labels = [(x, y, t) for x, y, t in toks
                  if re.fullmatch(r"-RT\d+(#\d+)?", t or "")]
        if not labels:
            continue
        for x, y, t in toks:
            if not re.fullmatch(r"\d{3,6}", t or ""):
                continue
            best, bd = None, 1e9
            for lx, ly, l in labels:
                dx, dy = abs(x - lx), abs(y - ly)
                if dx <= 40 and dy <= 45 and dx * dx + dy * dy < bd:
                    bd, best = dx * dx + dy * dy, l
            if best:
                cl = re.sub(r"#\d+$", "", best.lstrip("-"))
                for d, p in rt_devs.get(cl, ()):
                    out.setdefault(t, set()).add((d, p))
    _WIRE_LBL_CACHE[key] = out
    return out


def _fuse_holder_fuses(cur, conn_ids, ps_code, adj, rails=None):
    """Oprawka -FH/-FR -> osadzony element -F (kod + prąd z zestawu).

    Parowanie z geometrii schematu (_ps_fuse_rails['holders']) rozstrzyga
    oprawki o innym numerze niż element (F19 w FH15, F20 w FH1); jako
    fallback dokładny holder_code z zestawu bezpieczników — ale tylko gdy
    urządzenie tego kodu jest okablowane w raporcie (holder_code '-FH19'
    zgadnięty z '-F19' byłby zgadywaniem).
    Zwraca (fuse_of {holder_dev: fuse_clean}, ratings {clean: '20A'})."""
    ratings, hold_by_code = {}, {}
    try:
        for fr in cur.execute(
                "SELECT device_clean, rating, fuse_type, holder_code"
                "  FROM zuken_ps_fuses WHERE ps_code = ? ORDER BY id",
                (ps_code or "",)):
            fc = (fr["device_clean"] or "").strip()
            if fc:
                _rt = " ".join(x for x in ((fr["rating"] or "").strip(),
                                           (fr["fuse_type"] or "").strip())
                               if x and x.upper() != "UNI")
                ratings.setdefault(fc, _rt)
            hc = (fr["holder_code"] or "").strip()
            if hc and fc:
                hold_by_code.setdefault(hc, fc)
    except Exception:
        pass
    if rails is None:
        rails = _ps_fuse_rails(cur, conn_ids, ps_code, adj)
    fuse_of = {}
    for fc, hd in (rails.get("holders") or {}).items():
        if hd:
            fuse_of[hd] = fc
    adj_devs = {d for (d, _p) in adj}
    for hd, fc in hold_by_code.items():
        if hd in adj_devs:
            fuse_of.setdefault(hd, fc)
    return fuse_of, ratings


# ═══ Asystent: listy elementów wg kategorii ('bezpiecznik 7,5A', 'przekaźnik') ═══
_ASSIST_RATING_RE = re.compile(r"(?<![\w.,])(\d+(?:[.,]\d+)?)\s*A(?![A-Z0-9])")
_ASSIST_NUM_RE = re.compile(r"(?<![\w.,])(\d+(?:[.,]\d+)?)(?![\w.,])")
_ASSIST_GENERIC_LABELS = {v.upper() for k in ("installCircuit", "relayCtrl")
                          for v in ZS_MSG[k].values()}


def _assist_category(tok):
    if tok.startswith(("BEZPIECZNIK", "SICHERUNG")) or tok in ("FUSE", "FUSES"):
        return "fuse"
    if tok.startswith(("PRZEKAZNIK", "STYCZNIK")) or tok in (
            "RELAY", "RELAYS", "RELAIS", "CONTACTOR", "CONTACTORS"):
        return "relay"
    if tok.startswith(("GNIAZD", "STECKDOSE", "ZAPALNICZ")) or tok in (
            "SOCKET", "SOCKETS", "OUTLET", "OUTLETS", "JACK", "DOSE",
            "CIGARETTE", "LIGHTER"):
        return "socket"
    return ""


def _assist_amp(txt):
    m = _ASSIST_RATING_RE.search((txt or "").upper())
    return float(m.group(1).replace(",", ".")) if m else None


def _assist_fmt_amp(v):
    return (f"{v:g}".replace(".", ",")) + "A"


def _assist_text_match(q_toks, hay):
    h_toks = set(_circuit_tokens(" ".join(x for x in hay if x)))
    return all(any(_tokens_match(q, t) for t in h_toks) for q in q_toks)


def _assist_groups_match(groups, hay):
    """Jak _assist_text_match, ale dla grup tokenów (aliasy firmowe):
    każda grupa musi mieć trafienie w tokenach pola/funkcji."""
    h_toks = set(_circuit_tokens(" ".join(x for x in hay if x)))
    return all(any(_tokens_match(gt, t) for gt in g for t in h_toks)
               for g in groups)


def _assistant_list_impl(ps_code, query, lang="pl"):
    """Zapytanie kategorii -> klikalna lista elementów projektu PS.
    'bezpiecznik 7,5A' / '7,5A' / 'fuse 10A' -> bezpieczniki o tym prądzie,
    'przekaźnik' / 'relay horn' -> przekaźniki, 'gniazdo 12V' / 'gniazdo NAK'
    / 'zapalniczka' -> gniazda; pozostałe słowa zapytania filtrują po nazwach
    obwodów/sygnałów/funkcji i aliasach firmowych."""
    q = (query or "").strip()
    ps = (ps_code or "").strip().upper()
    if not q or not ps:
        return {"ok": False}
    folded = q.translate(_PL_FOLD).upper()
    conn = get_db()
    cur = conn.cursor()
    q_toks_all = _circuit_tokens(folded)
    # tokeny objęte frazą aliasu ('zapalniczka' w 'ZAPALNICZKA -> SOCKET;12V')
    # zostają filtrem kategorii — inaczej 'zapalniczka' dałaby wszystkie gniazda
    covered = set()
    for ptoks in _alias_map(cur):
        if all(any(_tokens_match(p, t) for t in q_toks_all) for p in ptoks):
            covered |= {t for t in q_toks_all
                        if any(_tokens_match(p, t) for p in ptoks)}
    cats = set()
    rest = folded
    for tok in re.findall(r"[A-Z]+", folded):
        c = _assist_category(tok)
        if c:
            cats.add(c)
            if tok not in covered:
                rest = re.sub(r"\b" + tok + r"\b", " ", rest)
    # kategorie bezpiecznik/przekaźnik wygrywają ze słowem 'gniazdo'
    # ('gniazdo przekaźnika' -> lista gniazd przekaźników)
    cat = ("fuse" if "fuse" in cats else
           "relay" if "relay" in cats else
           "socket" if "socket" in cats else "")
    # samo '30A' bywa też numerem przewodu — lista tylko gdy są trafienia
    explicit = bool(cat)
    amp = None
    m = _ASSIST_RATING_RE.search(rest)
    if m and cat in ("", "fuse"):
        amp = float(m.group(1).replace(",", "."))
        rest = rest[:m.start()] + " " + rest[m.end():]
        cat = "fuse"
    if not cat:
        return {"ok": False}

    rest_groups = _query_token_groups(rest, cur)

    if cat == "socket":
        # Gniazda: urządzenia BOM o funkcji/opisie z 'socket/gniazdo/outlet'
        # albo z kodem lokalizacji trafionym aliasem ('+NAK' dla 'gniazdo
        # NAK'). Filtry reszty zapytania (12V, USB, zewnętrzne…) idą przez
        # grupy tokenów z aliasami firmowymi.
        _cids, bom_ids = _ps_project_ids(cur, ps)
        items = []
        if bom_ids:
            ph = ",".join("?" for _ in bom_ids)
            sock_tok = {"SOCKET", "SOCKETS", "OUTLET", "OUTLETS", "JACK",
                        "GNIAZDO", "GNIAZDKO"}
            seen = {}
            for r in cur.execute(f"""
                    SELECT d.device_code, d.device_clean, d.function,
                           i.description
                    FROM zuken_bom_devices d
                    JOIN zuken_bom_items i ON i.id = d.bom_item_id
                    WHERE i.project_id IN ({ph}) ORDER BY d.id;""", bom_ids):
                code = (r["device_code"] or "").strip()
                clean = ((r["device_clean"] or "").strip()
                         or clean_device_code(code) or code)
                if not clean:
                    continue
                func = (r["function"] or "").strip()
                desc = (r["description"] or "").strip()
                # tokeny lokalizacji/systemu z pełnego kodu (+NAK-...)
                code_toks = set(_circuit_tokens(code))
                hay = func + " " + desc + " " + code
                ft = set(_circuit_tokens(hay))
                is_sock = bool(ft & sock_tok)
                # alias objęty tokenem kodu (np. NAK w '+NAK-G4')
                code_hit = bool(rest_groups) and any(
                    len(g) > 1 and (g & code_toks) for g in rest_groups)
                if not (is_sock or code_hit):
                    continue
                # elementy-etykiety BOM ('Generic Label White') to szum
                if "LABEL" in ft and not (ft & sock_tok):
                    continue
                if rest_groups and not _assist_groups_match(
                        rest_groups, [func, desc, code]):
                    continue
                if clean in seen:
                    continue
                seen[clean] = True
                loc_m = re.search(r"\+([A-Z0-9]+)", code)
                items.append({
                    "q": clean,
                    "code": code,
                    "badge": "+" + loc_m.group(1) if loc_m else "",
                    "label": func or desc,
                    "sub": desc if func and desc and desc != func else "",
                })
        conn.close()
        items.sort(key=lambda d: _natural_sort_key(d["q"]))
        return {"ok": True, "category": "socket", "ps_code": ps,
                "explicit": True, "rating": "",
                "filter": " ".join(_circuit_tokens(rest)),
                "items": items, "total": len(items)}

    conn.close()

    if cat == "fuse":
        data = get_ps_fuses(ps, limit=100000, lang=lang)
        if amp is None:
            mn = _ASSIST_NUM_RE.search(rest)
            if mn:
                v = float(mn.group(1).replace(",", "."))
                if any(_assist_amp(d.get("rating")) == v for d in data["items"]):
                    amp = v
                    rest = rest[:mn.start()] + " " + rest[mn.end():]
        q_toks = _circuit_tokens(rest)
        items = []
        for d in data["items"]:
            if amp is not None and _assist_amp(d.get("rating")) != amp:
                continue
            sigs = list(dict.fromkeys(
                (w.get("signal_name") or w.get("signal") or "").strip()
                for w in d.get("wires") or () if (w.get("signal_name") or w.get("signal"))))
            circ = (d.get("circuits") or "").strip()
            if circ.upper() in _ASSIST_GENERIC_LABELS:
                circ = ""
            if rest_groups and not _assist_groups_match(
                    rest_groups, [circ, d.get("description"), d.get("fuse_type"),
                                  d.get("device_clean"), d.get("holder_real_clean"), *sigs]):
                continue
            label = circ or ", ".join(sigs[:4]) or (d.get("description") or "")
            holder = d.get("holder_real_clean") or d.get("holder_clean") or ""
            items.append({
                "q": d.get("device_clean") or "",
                "code": d.get("device_code") or "",
                "badge": d.get("rating") or "",
                "label": label,
                "sub": " · ".join(x for x in (
                    (d.get("system") or "") + (d.get("location") or ""),
                    holder if holder != d.get("device_clean") else "",
                    d.get("fuse_type") or "") if x),
            })
        return {"ok": True, "category": "fuse", "ps_code": ps, "explicit": explicit,
                "rating": _assist_fmt_amp(amp) if amp is not None else "",
                "filter": " ".join(q_toks), "items": items, "total": len(items)}

    data = get_ps_relays(ps, limit=100000, lang=lang)
    q_toks = _circuit_tokens(rest)
    items = []
    for d in data["items"]:
        func = (d.get("function") or "").strip()
        if func.upper() in _ASSIST_GENERIC_LABELS:
            func = ""
        sigs = list(dict.fromkeys(
            (c.get("signal_name") or c.get("signal") or "").strip()
            for c in d.get("contacts") or () if (c.get("signal_name") or c.get("signal"))))
        if rest_groups and not _assist_groups_match(
                rest_groups, [func, d.get("description"), d.get("relay_type"),
                              d.get("device_clean"), clean_device_code(d.get("socket_code")), *sigs]):
            continue
        sock = clean_device_code(d.get("socket_code")) or ""
        items.append({
            "q": d.get("device_clean") or "",
            "code": d.get("device_code") or "",
            "badge": "",
            "label": func or (d.get("description") or d.get("relay_type") or ""),
            "sub": " · ".join(x for x in (
                (d.get("system") or "") + (d.get("location") or ""),
                sock if sock != d.get("device_clean") else "",
                d.get("relay_type") or "") if x),
        })
    return {"ok": True, "category": "relay", "ps_code": ps, "explicit": True, "rating": "",
            "filter": " ".join(q_toks), "items": items, "total": len(items)}


_KNOWN_DEV_CACHE = {}


def get_ps_device_codes(ps_code):
    """Kody aparatów projektu PS (końcówki '-X34', 'FH51', 'K1') — do
    zamiany kodów w tekstach asystenta na linki."""
    init_zuken_tables()
    conn = get_db()
    cur = conn.cursor()
    conn_ids, bom_ids = _ps_project_ids(cur, (ps_code or "").strip().upper())
    ids = conn_ids + bom_ids
    if not ids:
        conn.close()
        return []
    ph = ",".join("?" for _ in ids)
    cur.execute(f"SELECT COUNT(*), COALESCE(MAX(id),0) FROM zuken_connections WHERE project_id IN ({ph});", ids)
    key = (tuple(ids), tuple(cur.fetchone()))
    if key in _KNOWN_DEV_CACHE:
        conn.close()
        return _KNOWN_DEV_CACHE[key]
    devs = set()
    if conn_ids:
        phc = ",".join("?" for _ in conn_ids)
        cur.execute(f"""
            SELECT from_device FROM zuken_connections WHERE project_id IN ({phc})
            UNION SELECT to_device FROM zuken_connections WHERE project_id IN ({phc});
        """, conn_ids + conn_ids)
        devs.update(r[0] for r in cur.fetchall() if r[0])
    if bom_ids:
        phb = ",".join("?" for _ in bom_ids)
        cur.execute(f"""
            SELECT DISTINCT d.device_code FROM zuken_bom_devices d
            JOIN zuken_bom_items i ON i.id = d.bom_item_id
            WHERE i.project_id IN ({phb}) ORDER BY 1;
        """, bom_ids)
        devs.update(r[0] for r in cur.fetchall() if r[0])
    conn.close()
    out = set()
    for d in devs:
        sfx = d.strip().split("-")[-1].upper()
        if re.fullmatch(r"[A-Z]{1,4}\d{1,5}[A-Z']*", sfx):
            out.add(sfx)
        c = (clean_device_code(d) or "").upper()
        if re.fullmatch(r"[A-Z]{1,4}\d{1,5}[A-Z']*", c):
            out.add(c)
    res = sorted(out, key=_natural_sort_key)
    _KNOWN_DEV_CACHE[key] = res
    return res


def _get_ps_fuses_impl(ps_code, search="", limit=100, offset=0, lang="pl"):
    """Pobiera zestaw bezpieczników dla projektu PS z filtrowaniem."""
    if not ps_code:
        return {"items": [], "total": 0}
    ps_code = str(ps_code).strip().upper()
    init_zuken_tables()

    conn = get_db()
    cur = conn.cursor()

    cur.execute("SELECT COUNT(*) FROM zuken_ps_fuses WHERE ps_code = ?;", (ps_code,))
    cnt = cur.fetchone()[0]
    if cnt == 0:
        conn.close()
        generate_ps_technical_summaries(ps_code, lang=lang)
        conn = get_db()
        cur = conn.cursor()

    # Cache gotowej listy — zestaw jest niezmienny, dopóki nie zmienią się
    # dane źródłowe (raporty, schemat PDF, słownik, zdjęcia komponentów).
    cur.execute("SELECT COUNT(*), COALESCE(MAX(id),0) FROM zuken_ps_fuses WHERE ps_code = ?;", (ps_code,))
    f_cnt, f_max = cur.fetchone()
    cur.execute("SELECT COUNT(*), COALESCE(MAX(id),0) FROM zuken_connections;")
    c_cnt, c_max = cur.fetchone()
    cur.execute("SELECT COUNT(*), COALESCE(MAX(id),0) FROM zuken_bom_devices;")
    b_cnt, b_max = cur.fetchone()
    cur.execute("SELECT COUNT(*), COALESCE(SUM(LENGTH(prefix)),0) FROM zuken_glossary;"
                if db_layer.is_pg() else
                "SELECT COUNT(*), COALESCE(MAX(rowid),0) FROM zuken_glossary;")
    g_cnt, g_max = cur.fetchone()
    cur.execute("""
        SELECT id, file_mtime FROM zuken_pdf_schematics
        WHERE is_active = 1 AND COALESCE(doc_kind, 'schematic') = 'schematic'
        ORDER BY id DESC LIMIT 1;
    """)
    _s = cur.fetchone()
    img_sig = (0, 0.0)
    if os.path.isdir(BOM_IMAGES_DIR):
        try:
            img_files = [f for f in os.listdir(BOM_IMAGES_DIR)]
            img_sig = (len(img_files),
                       max((os.path.getmtime(os.path.join(BOM_IMAGES_DIR, f))
                            for f in img_files), default=0.0))
        except OSError:
            pass
    fingerprint = (ps_code, f_cnt, f_max, c_cnt, c_max, b_cnt, b_max,
                   g_cnt, g_max, _s["id"] if _s else 0,
                   _s["file_mtime"] if _s else 0, img_sig)
    cache_key = (fingerprint, search or "", limit, offset)
    if cache_key in _FUSE_LIST_CACHE:
        conn.close()
        return _FUSE_LIST_CACHE[cache_key]

    conditions = ["ps_code = ?"]
    params = [ps_code]

    if search:
        q_like = f"%{search.strip()}%"
        conditions.append("""
            (device_code LIKE ? OR device_clean LIKE ? OR rating LIKE ? OR
             fuse_type LIKE ? OR circuits LIKE ? OR holder_code LIKE ? OR description LIKE ?)
        """)
        params.extend([q_like, q_like, q_like, q_like, q_like, q_like, q_like])

    where_str = "WHERE " + " AND ".join(conditions)

    cur.execute(f"SELECT COUNT(*) FROM zuken_ps_fuses {where_str};", params)
    total_count = cur.fetchone()[0]

    cur.execute(f"""
        SELECT * FROM zuken_ps_fuses
        {where_str}
        ORDER BY system, location, device_clean
        LIMIT ? OFFSET ?;
    """, params + [limit, offset])

    rows = cur.fetchall()

    glossary = get_glossary_dict()

    def _gdesc(prefix, lang="desc_pl"):
        entry = glossary.get(prefix)
        if not entry:
            return ""
        return entry.get(lang) or entry.get("desc_pl") or ""

    # Projekty połączeń powiązane z tym PS (jak w generate_ps_technical_summaries)
    cur.execute("""
        SELECT id, filename FROM zuken_projects
        WHERE ps_codes LIKE ? OR filename LIKE ?
        ORDER BY id DESC;
    """, (f"%{ps_code}%", f"%{ps_code}%"))
    projects = [dict(r) for r in cur.fetchall()]
    if not projects:
        cur.execute("SELECT id, filename FROM zuken_projects ORDER BY id DESC;")
        projects = [dict(r) for r in cur.fetchall()]
    conn_proj_ids = [p["id"] for p in projects if "bom" not in (p["filename"] or "").lower()]

    con_format_ids = set()
    if conn_proj_ids:
        ph_fmt = ",".join("?" for _ in conn_proj_ids)
        cur.execute(f"""
            SELECT project_id FROM zuken_connections
            WHERE project_id IN ({ph_fmt}) AND wire_number IS NOT NULL AND wire_number != ''
            GROUP BY project_id;
        """, conn_proj_ids)
        con_format_ids = {r[0] for r in cur.fetchall()}

    def _norm_sig_wire(row):
        """Normalizuje parę (numer_przewodu, nazwa_sygnału) wg formatu projektu źródłowego."""
        sig = (row["signal"] or "").strip()
        wn = (row["wire_number"] or "").strip()
        if row["project_id"] in con_format_ids:
            return wn, sig
        return (wn or sig), (sig if wn else "")

    # Raporty Connection/BOM przypisują przewody do oprawki (-FH), a numeracja
    # bezpiecznika (-F) i oprawki bywa różna (np. -F18 siedzi w -FH36).
    # Parowanie odtwarzamy z sąsiedztwa etykiet na zaindeksowanych schematach PDF.
    cur.execute("SELECT raw_text FROM zuken_pdf_sheets WHERE raw_text LIKE '%-F%';")
    pdf_texts = [r[0] for r in cur.fetchall() if r and r[0]]

    def _pdf_holder_candidates(fuse_clean, loc_code):
        """Numery oprawek -FH narysowanych obok bezpiecznika na schemacie
        (ta sama +lokalizacja; głosowanie pomiędzy arkuszami)."""
        if not fuse_clean or not loc_code or not pdf_texts:
            return []
        pat_f = re.compile(r'-' + re.escape(fuse_clean) + r'(?![0-9A-Za-z])')
        pat_fh = re.compile(r'-FH(\d+)(?![0-9A-Za-z])')
        pat_loc = re.compile(re.escape(loc_code) + r'(?![0-9A-Za-z])')
        votes = {}
        for txt in pdf_texts:
            fh_positions = [
                (mh.start(), mh.group(1))
                for mh in pat_fh.finditer(txt)
                if pat_loc.search(txt[mh.end():mh.end() + 90])
            ]
            if not fh_positions:
                continue
            for mf in pat_f.finditer(txt):
                for pos, num in fh_positions:
                    if abs(pos - mf.start()) <= 450:
                        votes[num] = votes.get(num, 0) + 1
        if not votes:
            return ""
        best = max(votes, key=lambda n: votes[n])
        # Akceptuj tylko parowanie powtórzone na >=2 arkuszach albo bez konkurencji
        return best if (votes[best] >= 2 or len(votes) == 1) else ""

    # Aktywny schemat PDF tego PS i strony, na których narysowano
    # etykiety -F<n> — parowanie geometria etykiet musi brać schemat
    # projektu, a nie najnowszy aktywny globalnie (ten może być innego PS)
    _schem = _ps_fuse_schematic_row(cur, ps_code)
    schem_path = resolve_kb_filepath(_schem["filepath"], heal_db=True) \
        if _schem else None
    schem_mtime = _schem["file_mtime"] if _schem else None
    fuse_page_map = {}
    if _schem and schem_path and pypdf is not None and os.path.exists(schem_path):
        cur.execute("""
            SELECT page_number, symbol_name FROM zuken_pdf_symbols
            WHERE schematic_id = ? AND symbol_name LIKE '-F%' ORDER BY id;
        """, (_schem["id"],))
        for pg, sname in cur.fetchall():
            if re.fullmatch(r"-F\d+", sname or ""):
                fuse_page_map.setdefault(sname[1:], set()).add(pg)

    # Mapa przekaźnik -> skrzynka bezpieczników (-U) z raportu połączeń.
    # Etykiety -U3..-U17 nie są drukowane na schemacie — pozycja bezpiecznika
    # nad przekaźnikiem (przewód pionowy) pozwala przypisać właściwy slot.
    relay_to_u = {}
    if conn_proj_ids:
        ph_ru = ",".join("?" for _ in conn_proj_ids)
        cur.execute(f"""
            SELECT from_device, to_device FROM zuken_connections
            WHERE project_id IN ({ph_ru}) ORDER BY id;
        """, conn_proj_ids)
        for fr_dev, to_dev in cur.fetchall():
            for a, b in ((fr_dev, to_dev), (to_dev, fr_dev)):
                if a and b and re.fullmatch(r".*-U\d+", a) and re.fullmatch(r".*-RT\d+", b):
                    relay_to_u.setdefault(clean_device_code(b), set()).add(a)

    _ext_cache = {}

    def _external_harness(dev):
        """Złącze wiązki zewnętrznej (dostarczanej z urządzeniem, np. ORTUS) —
        obok etykiety złącza na schemacie stoi nazwa/artykuł dostawcy."""
        if not dev:
            return ""
        if dev in _ext_cache:
            return _ext_cache[dev]
        res = ""
        clean = clean_device_code(dev) or ""
        # sprawdzamy tylko złącza — dopisek dostawcy dotyczy połowy złącza
        if re.fullmatch(r"X\d+[A-Z']*", clean):
            pat = re.compile(r"-" + re.escape(clean) + r"(?![0-9A-Za-z])")
            like = "%" + clean.replace("%", "").replace("_", "") + "%"
            cur.execute("SELECT raw_text FROM zuken_pdf_sheets WHERE raw_text LIKE ?;", (like,))
            for (txt,) in cur.fetchall():
                if not txt:
                    continue
                for m in pat.finditer(txt):
                    frag = txt[max(0, m.start() - 250):m.end() + 250].upper()
                    if "ORTUS" in frag:
                        res = "ORTUS"
                        break
                if res:
                    break
        _ext_cache[dev] = res
        return res

    def _resolve_dev_label(clean, sys_code, loc_code):
        """Etykieta z PDF (np. FH36) -> pełny kod urządzenia z BOM/raportów.
        Prefiks lokalizacji bezpiecznika ma pierwszeństwo, ale nie jest wymagany
        (oprawka bywa w innej lokalizacji, np. -F20 z =CAB+BFC siedzi w -FH1 z +TWR).
        Przy remisie wygrywa kandydat okablowany w raportach TEGO projektu —
        inaczej wygrywa alfabetycznie urządzenie z innego PS (=CAB+BSI-FH15
        z Walii zamiast =CAB+TWR-FH15 z EoE)."""
        cands = clean_to_devs.get(clean) or []
        if not cands:
            return ""
        pref = f"{sys_code or ''}{loc_code or ''}-{clean}"
        if pref in cands:
            return pref
        wired = [d for d in cands if d in conn_devs]
        return (wired or cands)[0]

    _geo_cache = {}

    def _pdf_geometry_candidates(fuse_clean, sys_code, loc_code):
        """Oprawka wg geometrii schematu: najbliższa etykieta -FH/-U obok -F,
        a gdy brak — slot -U powiązany z przekaźnikiem narysowanym pod -F."""
        if not fuse_clean or fuse_clean.startswith(("FH", "FR")):
            return []
        if fuse_clean in _geo_cache:
            return _geo_cache[fuse_clean]
        votes = {}
        for pg in fuse_page_map.get(fuse_clean, ()):
            items = _pdf_page_label_positions(_schem["id"], schem_path, pg, schem_mtime)
            # Dopasowanie F <-> oprawka (FH/U) minimalizujące sumę odległości
            # na stronie — "najbliższa etykieta" zawodzi, gdy etykiety są
            # upakowane (np. na ark. 51: F19 jest bliżej FH1, ale fizycznie
            # FH1 zawiera F20 — poprawny przydział to F20-FH1, F19-FH15).
            holders = [(x, y, l) for x, y, l in items
                       if l.startswith("-FH") or re.fullmatch(r"-U\d+", l)]
            fuses = [(x, y, l) for x, y, l in items if re.fullmatch(r"-F\d+", l)]
            edges = []
            for fi, (fx, fy, flab) in enumerate(fuses):
                for hi, (hx, hy, hl) in enumerate(holders):
                    d2 = (hx - fx) ** 2 + (hy - fy) ** 2
                    lim = 140 if hl.startswith("-FH") else 90
                    if d2 <= lim * lim:
                        edges.append((d2, fi, hi))
            assign = _min_cost_pairs(edges, len(fuses), len(holders))
            # Bezpieczniki bez oprawki obok: przewód schodzi pionowo do
            # przekaźnika — dopasowanie min-cost po |dx| (etykiety RT są
            # przesunięte o stały offset, więc "najbliższy" myli sąsiadów).
            relays = [(x, y, l) for x, y, l in items if re.fullmatch(r"-RT\d+", l)]
            edges_rt = []
            for fi, (fx, fy, flab) in enumerate(fuses):
                if fi in assign:
                    continue
                for ri, (rx, ry, rl) in enumerate(relays):
                    dx = rx - fx
                    dy = fy - ry
                    # w kolumnie bywa kilka przekaźników — wygrywa najbliższy
                    if abs(dx) <= 40 and dy >= 20:
                        edges_rt.append((dx * dx + dy * dy, fi, ri))
            assign_rt = _min_cost_pairs(edges_rt, len(fuses), len(relays))
            for fi, (fx, fy, lab) in enumerate(fuses):
                if lab != "-" + fuse_clean:
                    continue
                hi = assign.get(fi)
                if hi is not None:
                    code = _resolve_dev_label(holders[hi][2].lstrip("-"),
                                              sys_code, loc_code)
                    if code:
                        votes[code] = votes.get(code, 0) + 1
                else:
                    ri = assign_rt.get(fi)
                    if ri is not None:
                        # Slot -U poznajemy po powiązaniu -U -> -RT w raporcie
                        for udev in sorted(relay_to_u.get(relays[ri][2].lstrip("-"), ())):
                            votes[udev] = votes.get(udev, 0) + 1
        out = sorted(votes, key=lambda c: (-votes[c], c))
        _geo_cache[fuse_clean] = out
        return out

    _cand_cache = {}

    def _fuse_holder_candidates(fuse_clean, sys_code, loc_code):
        """Kandydaci na oprawkę: geometria PDF (FH/U), potem głosowanie
        tekstowe -FH jako fallback. Wiersze oprawek (-FH/-FR) nie dostają
        własnej oprawki."""
        if not fuse_clean or fuse_clean.startswith(("FH", "FR")):
            return []
        key = (fuse_clean, sys_code or "", loc_code or "")
        if key in _cand_cache:
            return _cand_cache[key]
        out, seen = [], set()
        for c in _pdf_geometry_candidates(fuse_clean, sys_code, loc_code):
            if c and c not in seen:
                seen.add(c)
                out.append(c)
        fh_num = _pdf_holder_candidates(fuse_clean, loc_code)
        if fh_num:
            c = _resolve_dev_label("FH" + fh_num, sys_code, loc_code) or f"{sys_code}{loc_code}-FH{fh_num}"
            if c not in seen:
                seen.add(c)
                out.append(c)
        _cand_cache[key] = out
        return out

    def _fuse_wires(device_code, holder_code, fuse_clean="", loc_code="", sys_code="", rating=""):
        """Przewody dochodzące do bezpiecznika / jego oprawki (jak styki przekaźnika).
        Zwraca (wires, holder_used) — holder_used to kod oprawki, która faktycznie
        wystąpiła w połączeniach (może mieć inny numer niż bezpiecznik)."""
        if not conn_proj_ids:
            return [], ""
        search_devs = [d for d in (device_code, holder_code) if d]
        wires, matched = _query_fuse_wires(search_devs)
        if wires:
            return wires, (holder_code if holder_code in matched else "")
        if fuse_clean:
            # Oprawka o innym numerze niż bezpiecznik — parowanie z etykiet schematu
            for alt_holder in _fuse_holder_candidates(fuse_clean, sys_code, loc_code):
                if alt_holder in (device_code, holder_code):
                    continue
                wires, matched = _query_fuse_wires([d for d in (device_code, alt_holder) if d])
                if wires:
                    return wires, (alt_holder if alt_holder in matched else "")
            # element w raporcie pod nazwą z doklejonym prądem: -F8_3A
            rnorm = re.sub(r"[^0-9A-Z]", "", (rating or "").upper())
            if rnorm:
                cands = [d for d in clean_to_devs.get(f"{fuse_clean}_{rnorm}", ())
                         if d not in (device_code, holder_code)]
                pref = (device_code or "").rsplit("-", 1)[0] \
                    if device_code and "-" in device_code else ""
                pick = next((d for d in cands if pref and d.startswith(pref)),
                            next((d for d in cands if d in conn_devs),
                                 cands[0] if cands else ""))
                if pick:
                    wires, _m = _query_fuse_wires(
                        [d for d in (device_code, pick) if d])
                    # nawet gdy wiersze raportu nie niosą atrybutów przewodu
                    # (ślepe zapisy) — pick to i tak właściwy element
                    return wires, pick
            # element -F<n>_BOX: gniazdo to piny nA/nB urządzenia-skrzynki -A
            mb = re.fullmatch(r"F(\d+)_BOX", fuse_clean)
            if mb:
                want = {mb.group(1) + "A", mb.group(1) + "B"}
                ph_b = ",".join("?" for _ in conn_proj_ids)
                cur.execute(f"""
                    SELECT DISTINCT from_device AS dev, from_pin AS pin
                    FROM zuken_connections WHERE project_id IN ({ph_b})
                    UNION
                    SELECT to_device, to_pin
                    FROM zuken_connections WHERE project_id IN ({ph_b});
                """, conn_proj_ids + conn_proj_ids)
                a_pins = {}
                for bd, bp in cur.fetchall():
                    if bd and re.fullmatch(r".*-A\d+", bd) and bp in want:
                        a_pins.setdefault(bd, set()).add(bp)
                bcands = [d for d, ps in a_pins.items() if want <= ps]
                if len(bcands) == 1:
                    wires, _m = _query_fuse_wires(bcands)
                    wires = [w for w in wires if w.get("pin") in want]
                    return wires, bcands[0]
        return [], ""

    def _query_fuse_wires(search_devs):
        if not search_devs:
            return [], set()
        ph_devs = ",".join("?" for _ in search_devs)
        ph_conn = ",".join("?" for _ in conn_proj_ids)
        con_prio = ""
        con_params = ()
        if con_format_ids:
            ph_cfmt = ",".join("?" for _ in con_format_ids)
            con_prio = f"ORDER BY CASE WHEN project_id IN ({ph_cfmt}) THEN 0 ELSE 1 END, id"
            con_params = tuple(con_format_ids)
        cur.execute(f"""
            SELECT project_id, from_device, from_pin, to_device, to_pin, signal, signal_name,
                   wire_number, wire_color, cross_section, wire_type, length
            FROM zuken_connections
            WHERE (from_device IN ({ph_devs}) OR to_device IN ({ph_devs}))
              AND project_id IN ({ph_conn})
            {con_prio or "ORDER BY id"};
        """, tuple(search_devs + search_devs + conn_proj_ids) + con_params)

        seen = {}
        wires = []
        matched_devs = set()
        for cr in cur.fetchall():
            fd = (cr["from_device"] or "").strip()
            td = (cr["to_device"] or "").strip()
            if fd in search_devs and td in search_devs:
                continue  # połączenie wewnętrzne bezpiecznik <-> oprawka
            is_from = fd in search_devs
            if is_from:
                matched_devs.add(fd)
            elif td in search_devs:
                matched_devs.add(td)
            else:
                continue
            pin = (cr["from_pin"] if is_from else cr["to_pin"]) or ""
            pin = pin.strip()
            target = (td if is_from else fd)
            target_p = ((cr["to_pin"] if is_from else cr["from_pin"]) or "").strip()
            w_num, sig = _norm_sig_wire(cr)
            c_len = (cr["length"] or "").strip()
            try:
                c_len = str(int(round(float(c_len))))
            except (ValueError, TypeError):
                pass
            if c_len in ("0", "0.0"):
                c_len = ""
            entry = {
                "pin": pin,
                "wire_number": w_num,
                "signal": sig,
                "signal_name": (cr["signal_name"] or "").strip(),
                "wire_color": (cr["wire_color"] or "").strip(),
                "cross_section": (cr["cross_section"] or "").strip(),
                "wire_type": (cr["wire_type"] or "").strip(),
                "length": c_len,
                "target_device": target,
                "target_pin": target_p,
            }
            if not (w_num or sig or entry["wire_color"] or entry["cross_section"] or c_len):
                continue  # "ślepy" zapis bez danych przewodu
            key = (pin, target, target_p, w_num)
            if key in seen:
                for fld in ("signal", "signal_name", "wire_color", "cross_section", "wire_type", "length"):
                    if not seen[key][fld] and entry[fld]:
                        seen[key][fld] = entry[fld]
                continue
            entry["target_desc"] = explain_device_code(target, glossary, lang=lang) if target else ""
            ext = _external_harness(target)
            if ext:
                entry["external"] = ext
            seen[key] = entry
            wires.append(entry)

        # Segment oprawka(-U/-FH) -> przekaźnik nie niesie atrybutów przewodu,
        # ale ten sam przewód jest zapisany jako -RT -> kolejne urządzenie
        # (np. U17->RT94 bez danych, a RT94->RT171: 389 / 16mm² / Czerwony).
        # Uzupełniamy z sąsiedniego wiersza o tym samym urządzeniu i sygnale.
        need = [w for w in wires if not (w["wire_number"] and w["wire_color"])]
        if need:
            tgts = {w["target_device"] for w in need if w["target_device"]}
            if tgts:
                ph_t = ",".join("?" for _ in tgts)
                cur.execute(f"""
                    SELECT project_id, from_device, to_device, signal, signal_name,
                           wire_number, wire_color, cross_section, wire_type, length
                    FROM zuken_connections
                    WHERE (from_device IN ({ph_t}) OR to_device IN ({ph_t}))
                      AND project_id IN ({ph_conn}) ORDER BY id;
                """, tuple(tgts) + tuple(tgts) + tuple(conn_proj_ids))
                siblings = defaultdict(list)
                for cr in cur.fetchall():
                    wn2, sg2 = _norm_sig_wire(cr)
                    if not (wn2 or sg2 or cr["wire_color"] or cr["cross_section"]):
                        continue
                    for dev in (cr["from_device"], cr["to_device"]):
                        if dev in tgts:
                            for k in (sg2, wn2):
                                if k:
                                    siblings[(dev, k)].append(cr)
                for w in need:
                    for key in ((w["target_device"], w["signal"]),
                                (w["target_device"], w["wire_number"])):
                        if not key[1]:
                            continue
                        for cr in siblings.get(key, ()):
                            wn2, sg2 = _norm_sig_wire(cr)
                            if not w["wire_number"] and wn2:
                                w["wire_number"] = wn2
                            if not w["signal"] and sg2:
                                w["signal"] = sg2
                            if not w["signal_name"] and (cr["signal_name"] or "").strip():
                                w["signal_name"] = cr["signal_name"].strip()
                            if not w["wire_color"] and (cr["wire_color"] or "").strip():
                                w["wire_color"] = cr["wire_color"].strip()
                            if not w["cross_section"] and (cr["cross_section"] or "").strip():
                                w["cross_section"] = cr["cross_section"].strip()
                            if not w["wire_type"] and (cr["wire_type"] or "").strip():
                                w["wire_type"] = cr["wire_type"].strip()
                            if not w["length"] and (cr["length"] or "").strip() not in ("", "0", "0.0"):
                                try:
                                    w["length"] = str(int(round(float(cr["length"]))))
                                except (ValueError, TypeError):
                                    w["length"] = cr["length"].strip()

        wires.sort(key=lambda w: (_natural_sort_key(w["pin"]), _natural_sort_key(w["target_device"] or "")))
        return wires, matched_devs

    # Zbiór urządzeń istniejących w BOM/raportach — do weryfikacji nominalnej oprawki
    known_devs = set()
    cur.execute("SELECT DISTINCT device_code FROM zuken_bom_devices;")
    known_devs.update(r[0] for r in cur.fetchall() if r[0])
    conn_devs = set()
    if conn_proj_ids:
        ph_kd = ",".join("?" for _ in conn_proj_ids)
        cur.execute(f"""
            SELECT DISTINCT from_device AS dev FROM zuken_connections WHERE project_id IN ({ph_kd})
            UNION
            SELECT DISTINCT to_device FROM zuken_connections WHERE project_id IN ({ph_kd});
        """, conn_proj_ids + conn_proj_ids)
        conn_devs.update(r[0] for r in cur.fetchall() if r[0])
        known_devs |= conn_devs

    clean_to_devs = {}
    for dev in sorted(known_devs):
        c = clean_device_code(dev)
        if c:
            clean_to_devs.setdefault(c, []).append(dev)

    # "Drugi koniec przewodu" — graf połączeń do przejścia przez złącza
    adj = _wire_adjacency(cur, conn_proj_ids)
    _, _bom_ids_f = _ps_project_ids(cur, ps_code)
    dev_funcs = _device_function_map(cur, _bom_ids_f)

    items = []
    for r in rows:
        d = dict(r)
        d["details"] = json.loads(d.get("details_json") or "[]")
        d["holder_clean"] = (clean_device_code(d.get("holder_code"))
                             or clean_device_code(d.get("box_code"))
                             or (d["device_clean"] if str(d.get("device_clean") or "").startswith("FH") else ""))
        d["system_desc"] = _gdesc(d.get("system"))
        d["location_desc"] = _gdesc(d.get("location"))
        d["system_desc_en"] = _gdesc(d.get("system"), "desc_en")
        d["location_desc_en"] = _gdesc(d.get("location"), "desc_en")
        d["image_url"] = find_local_component_image(d.get("article_number"))
        wires, holder_used = _fuse_wires(d.get("device_code"), d.get("holder_code"),
                                       d.get("device_clean"), d.get("location"), d.get("system"),
                                       d.get("rating"))
        if not holder_used:
            # Oprawka sparowana na schemacie, ale bez przewodów w raporcie
            for cand in _fuse_holder_candidates(d.get("device_clean"),
                                                d.get("system"), d.get("location")):
                if cand in known_devs and cand != d.get("device_code"):
                    holder_used = cand
                    break
        if not holder_used and d.get("holder_code") in known_devs:
            holder_used = d["holder_code"]
        for w in wires:
            _annotate_wire_far_end(w, d.get("device_code"), w.get("pin"), adj, glossary, dev_funcs, lang=lang)
        d["wires"] = wires
        d["holder_real"] = holder_used
        d["holder_real_clean"] = clean_device_code(holder_used)
        items.append(d)

    # Scal wiersz oprawki (-FH) z wierszem jej bezpiecznika (-F) — jeden zespół
    by_code = {d["device_code"]: d for d in items}
    merged_codes = set()
    for d in items:
        hrow = by_code.get(d.get("holder_real") or "")
        if hrow is None or hrow is d:
            continue
        # wiersz -FH/-FR to gniazdo, nie osobny bezpiecznik — jego 'rating'
        # to katalogowy limit ('up to 30A'), więc scalamy niezależnie od
        # prądu; przy innych wierszach różny prąd = inny aparat (nie scalamy)
        h_is_holder = str(hrow.get("device_clean") or "").startswith(("FH", "FR"))
        if not h_is_holder and hrow.get("rating") and d.get("rating") \
                and hrow["rating"] != d["rating"]:
            continue
        d["holder_article"] = hrow.get("article_number") or ""
        d["holder_supplier"] = hrow.get("supplier") or ""
        d["holder_description"] = hrow.get("description") or ""
        d["holder_image_url"] = hrow.get("image_url")
        if h_is_holder and hrow.get("circuits") and (
                not d.get("circuits")
                or d["circuits"] == zsmsg("installCircuit", lang)):
            # obwody oprawki trafiają do wiersza bezpiecznika — to ten sam
            # tor przewodów, a generyczny 'Obwód instalacji' nic nie mówi
            d["circuits"] = hrow["circuits"]
        merged_codes.add(hrow["device_code"])
    if merged_codes:
        items = [d for d in items if d["device_code"] not in merged_codes]

    # Artykuł oprawki z BOM — także dla skrzynek -U, które nie mają
    # własnego wiersza w tabeli bezpieczników
    missing_holder = {d["holder_real"] for d in items
                      if d.get("holder_real") and not d.get("holder_article")}
    if missing_holder:
        ph_h = ",".join("?" for _ in missing_holder)
        cur.execute(f"""
            SELECT d.device_code, i.article_number, i.supplier, i.description
            FROM zuken_bom_devices d JOIN zuken_bom_items i ON i.id = d.bom_item_id
            WHERE d.device_code IN ({ph_h}) ORDER BY d.id;
        """, tuple(missing_holder))
        holder_bom = {}
        for hcode, hart, hsup, hdesc in cur.fetchall():
            holder_bom.setdefault(hcode, (hart, hsup, hdesc))
        for d in items:
            hb = holder_bom.get(d.get("holder_real") or "")
            if hb:
                d["holder_article"] = hb[0] or ""
                d["holder_supplier"] = hb[1] or ""
                d["holder_description"] = hb[2] or ""

    # Scal urządzenia bez lokalizacji (-F18) z kwalifikowanym odpowiednikiem
    # (=CAB+TWR-F18) — ten sam aparat figuruje w BOM pod dwoma oznaczeniami
    qualified = {}
    for d in items:
        if (d.get("system") or d.get("location")) and d.get("device_clean"):
            qualified.setdefault(d["device_clean"], []).append(d)

    def _is_bare_alias(d):
        if d.get("system") or d.get("location"):
            return False
        cands = qualified.get(d.get("device_clean") or "")
        if not cands or len(cands) != 1:
            return False
        q = cands[0]
        return (not d.get("article_number") or not q.get("article_number")
                or d["article_number"] == q["article_number"])

    items = [d for d in items if not _is_bare_alias(d)]

    # Oprawki -FH/-FR: 'rating' ich wiersza to katalogowy limit gniazda
    # ('up to 30A'), nie osadzony bezpiecznik — pokazujemy faktyczny
    # element -F (odwrotność holder_real).
    fuse_in = {}
    for d in items:
        if str(d.get("device_clean") or "").startswith(("FH", "FR")):
            continue
        hd = d.get("holder_real") or ""
        if hd and hd not in fuse_in:
            fuse_in[hd] = d
    for d in items:
        if str(d.get("device_clean") or "").startswith(("FH", "FR")):
            d["is_holder"] = True   # wiersz-gniazdo, nie bezpiecznik
            f = fuse_in.get(d.get("device_code") or "")
            if f:
                d["fuse_in"] = {"clean": f.get("device_clean") or "",
                                "rating": f.get("rating") or ""}
            d["description"] = _strip_holder_rating_text(d.get("description"))
        elif d.get("holder_description"):
            d["holder_description"] = _strip_holder_rating_text(
                d["holder_description"])

    # Pozycje bezpieczników w skrzynkach niewidoczne w raporcie (box
    # COMMS IGN/PERM — wykryte geometrią PDF) — syntetyczne wiersze.
    # Dedupe: pomijamy gdy out_dev już zasilany przez wiersz z BOM.
    box_rows = cur.execute("""
        SELECT box_name, cell, rating, out_dev, out_signal, feed_label,
               page_number, confidence
        FROM zuken_ps_box_fuses WHERE ps_code = ?
        ORDER BY box_name, pos_y DESC, pos_x;""", (ps_code,)).fetchall()
    _bq_toks = [t for t in (search or "").lower().split() if t]
    for br in box_rows:
        clean = "{} {}".format(br["box_name"], br["cell"])
        if _bq_toks and not all(t in clean.lower()
                                or t in (br["out_signal"] or "").lower()
                                or t in (br["feed_label"] or "").lower()
                                for t in _bq_toks):
            continue
        dev = clean.replace(" ", "-")
        wires = []
        if br["out_dev"]:
            bare = br["out_dev"].lstrip('-').rstrip("'\"")
            qds = [d for d in conn_devs
                   if (d or '').rsplit('-', 1)[-1].rstrip("'\"") == bare]
            wires, _m = _query_fuse_wires(qds or [br["out_dev"]])
        items.append({
            "device_code": dev, "device_clean": clean,
            "rating": br["rating"] or "", "fuse_type": "UNI",
            "article_number": "", "supplier": "", "description": "",
            "holder_real": br["box_name"], "holder_real_clean": br["box_name"],
            "system": "", "location": "", "system_desc": "", "location_desc": "",
            "system_desc_en": "", "location_desc_en": "",
            "circuits": br["out_signal"] or "",
            "wires": wires, "image_url": None,
            "is_box_fuse": True, "box_cell": br["cell"],
            "confidence": br["confidence"],
        })

    # Łatki 'box_fuse' (schema_audit): korekta/dopisanie pozycji skrzynki —
    # nakładane przy odczycie, żeby przetrwały regenerację zuken_ps_box_fuses.
    def _box_item(clean, rating, out_dev, out_sig, feed, pid, conf="patch"):
        dev = clean.replace(" ", "-")
        wires = []
        if out_dev:
            bare = out_dev.lstrip('-').rstrip("'\"")
            qds = [d for d in conn_devs
                   if (d or '').rsplit('-', 1)[-1].rstrip("'\"") == bare]
            wires, _m = _query_fuse_wires(qds or [out_dev])
        return {
            "device_code": dev, "device_clean": clean,
            "rating": rating or "", "fuse_type": "UNI",
            "article_number": "", "supplier": "", "description": "",
            "holder_real": clean.rsplit(" ", 1)[0],
            "holder_real_clean": clean.rsplit(" ", 1)[0],
            "system": "", "location": "", "system_desc": "", "location_desc": "",
            "system_desc_en": "", "location_desc_en": "",
            "circuits": out_sig or "", "wires": wires, "image_url": None,
            "is_box_fuse": True, "box_cell": clean.rsplit(" ", 1)[-1],
            "confidence": conf, "patched": pid,
        }
    for _pid, _p in _active_patches(cur, ps_code, "box_fuse"):
        _bn = (_p.get("box_name") or "").strip().upper()
        _cl = (_p.get("cell") or "").strip().upper()
        if not _bn or not _cl:
            continue
        _it = next((d for d in items if d.get("is_box_fuse")
                    and (d.get("holder_real_clean") or "").upper() == _bn
                    and (d.get("box_cell") or "").upper() == _cl), None)
        if _it:
            if _p.get("rating"):
                _it["rating"] = _p["rating"]
            if _p.get("out_dev"):
                _bare = _p["out_dev"].lstrip('-').rstrip("'\"")
                _qds = [d for d in conn_devs
                        if (d or '').rsplit('-', 1)[-1].rstrip("'\"") == _bare]
                _it["wires"], _ = _query_fuse_wires(_qds or [_p["out_dev"]])
            _it["patched"] = _pid
        else:
            items.append(_box_item(f"{_bn} {_cl}", _p.get("rating") or "",
                                   _p.get("out_dev") or "", "",
                                   _p.get("box_name") or "", _pid))

    # Sortowanie naturalne wg numeru bezpiecznika: F1, F2, ..., F12, FH36
    def _fuse_num_key(d):
        c = str(d.get("device_clean") or "")
        m = re.search(r"(\d+)", c)
        return (int(m.group(1)) if m else 99999, c.lower())

    items.sort(key=_fuse_num_key)

    conn.close()
    result = {
        "items": items,
        "total": len(items),
        "ps_code": ps_code,
        "limit": limit,
        "offset": offset
    }
    _FUSE_LIST_CACHE[cache_key] = result
    return result


def _get_ps_relays_impl(ps_code, search="", limit=100, offset=0, lang="pl"):
    """Pobiera zestaw przekaźników dla projektu PS z filtrowaniem."""
    if not ps_code:
        return {"items": [], "total": 0}
    ps_code = str(ps_code).strip().upper()
    init_zuken_tables()

    conn = get_db()
    cur = conn.cursor()

    cur.execute("SELECT COUNT(*) FROM zuken_ps_relays WHERE ps_code = ?;", (ps_code,))
    cnt = cur.fetchone()[0]
    if cnt == 0:
        conn.close()
        generate_ps_technical_summaries(ps_code, lang=lang)
        conn = get_db()
        cur = conn.cursor()

    conditions = ["ps_code = ?"]
    params = [ps_code]

    if search:
        q_like = f"%{search.strip()}%"
        conditions.append("""
            (device_code LIKE ? OR device_clean LIKE ? OR function LIKE ? OR
             relay_type LIKE ? OR supplier LIKE ? OR description LIKE ? OR socket_code LIKE ?)
        """)
        params.extend([q_like, q_like, q_like, q_like, q_like, q_like, q_like])

    where_str = "WHERE " + " AND ".join(conditions)

    cur.execute(f"SELECT COUNT(*) FROM zuken_ps_relays {where_str};", params)
    total_count = cur.fetchone()[0]

    cur.execute(f"""
        SELECT * FROM zuken_ps_relays
        {where_str}
        ORDER BY system, location, function, device_clean
        LIMIT ? OFFSET ?;
    """, params + [limit, offset])

    rows = cur.fetchall()

    glossary = get_glossary_dict()

    def _gdesc(prefix, lang="desc_pl"):
        entry = glossary.get(prefix)
        if not entry:
            return ""
        return entry.get(lang) or entry.get("desc_pl") or ""

    items = []
    for r in rows:
        d = dict(r)
        d["contacts"] = json.loads(d.get("contacts_json") or "[]")
        if d.get("article_number"):
            d["image_url"] = find_local_component_image(d["article_number"]) or d.get("image_url") or ""
        d["system_desc"] = _gdesc(d.get("system"))
        d["location_desc"] = _gdesc(d.get("location"))
        d["system_desc_en"] = _gdesc(d.get("system"), "desc_en")
        d["location_desc_en"] = _gdesc(d.get("location"), "desc_en")
        items.append(d)

    # "Drugi koniec przewodu" — końcowe urządzenie za złączami/rozgałęźnikami
    conn_ids, bom_ids = _ps_project_ids(cur, ps_code)
    adj = _wire_adjacency(cur, conn_ids)
    if adj:
        dev_funcs = _device_function_map(cur, bom_ids)
        for d in items:
            for c in d.get("contacts") or []:
                _annotate_wire_far_end(c, d.get("device_code"), c.get("pin"), adj, glossary, dev_funcs, lang=lang)

    conn.close()
    return {
        "items": items,
        "total": total_count,
        "ps_code": ps_code,
        "limit": limit,
        "offset": offset
    }


def export_ps_summary_csv(ps_code, summary_type="connectors", lang="pl"):
    """
    Generuje plik CSV z zestawieniem (złącza z pinoutem, bezpieczniki lub przekaźniki).
    Zawiera znacznik BOM UTF-8 (\ufeff) dla bezproblemowego otwierania w polskim MS Excel.
    """
    if not ps_code:
        return ""
    ps_code = str(ps_code).strip().upper()

    output = io.StringIO()
    output.write("\ufeff") # UTF-8 BOM
    writer = csv.writer(output, delimiter=";", quoting=csv.QUOTE_MINIMAL)

    if summary_type == "connectors":
        writer.writerow(zshdr("connectors", lang))
        data = get_ps_connectors(ps_code, limit=5000, lang=lang)
        for item in data.get("items", []):
            pins = item.get("pins", [])
            loc_desc = item.get("location_desc_t") or item["location_desc"]
            if not pins:
                writer.writerow([
                    ps_code, item["device_code"], item["device_clean"], item["system"], item["location"],
                    loc_desc, item["article_number"], item["supplier"], item["description"],
                    item["pin_count"], "", "", "", "", "", "", "", "", ""
                ])
            else:
                for p_group in pins:
                    pin_num = p_group.get("pin", "")
                    for conn_info in p_group.get("connections", []):
                        writer.writerow([
                            ps_code, item["device_code"], item["device_clean"], item["system"], item["location"],
                            loc_desc, item["article_number"], item["supplier"], item["description"],
                            item["pin_count"], pin_num, conn_info.get("signal", ""), conn_info.get("wire_number", ""),
                            conn_info.get("wire_color_t") or conn_info.get("wire_color", ""), conn_info.get("cross_section", ""),
                            conn_info.get("wire_type", ""), conn_info.get("target_device", ""),
                            conn_info.get("target_pin", ""), conn_info.get("target_desc_t") or conn_info.get("target_desc", "")
                        ])

    elif summary_type == "fuses":
        writer.writerow(zshdr("fuses", lang))
        data = get_ps_fuses(ps_code, limit=2000, lang=lang)
        for item in data.get("items", []):
            writer.writerow([
                ps_code, item["device_code"], item["device_clean"], item["rating"], item["fuse_type"],
                item["holder_code"], item["box_code"], item["system"], item["location"],
                item.get("circuits_t") or item["circuits"], item["article_number"], item["supplier"], item["description"]
            ])

    elif summary_type == "relays":
        writer.writerow(zshdr("relays", lang))
        data = get_ps_relays(ps_code, limit=2000, lang=lang)
        for item in data.get("items", []):
            loc_desc = item.get("location_desc_t") or item.get("location_desc") or ""
            func = item.get("function_t") or item["function"]
            contacts = item.get("contacts", [])
            if not contacts:
                writer.writerow([
                    ps_code, item["device_code"], item["device_clean"], func, item["relay_type"],
                    item["supplier"], item["socket_code"], item["system"], item["location"], loc_desc,
                    "", "", "", "", "", "", "", "", ""
                ])
            else:
                for c in contacts:
                    pin_lbl = c.get("pin", "")
                    if c.get("relay_pin") and c["relay_pin"] != pin_lbl:
                        pin_lbl = f"{pin_lbl}/{c['relay_pin']}"
                    writer.writerow([
                        ps_code, item["device_code"], item["device_clean"], func, item["relay_type"],
                        item["supplier"], item["socket_code"], item["system"], item["location"], loc_desc,
                        f"Pin {pin_lbl} ({c.get('role', '')})".strip(),
                        c.get("signal", ""), c.get("wire_number", ""),
                        c.get("wire_color_t") or c.get("wire_color", ""),
                        c.get("cross_section", ""), c.get("length", ""),
                        c.get("target_device", ""), c.get("target_pin", ""),
                        c.get("target_desc_t") or c.get("target_desc", "")
                    ])

    return output.getvalue()


# ═══════════════════════════════════════════════════════════════════
# WRAPPERY LOKALIZUJĄCE — publiczne funkcje API zwracają payload z
# polami <klucz>_t (tłumaczenie wg wybranego języka UI). Implementacje
# pod nazwami *_impl (wywołania wewnętrzne idą przez wrapper — pola _t
# przechodzą, a CSV używa ich z fallbackiem na oryginał).
# ═══════════════════════════════════════════════════════════════════

def get_controller_diagnostic_info(ps_code=None, query_text="", lang="pl"):
    return _localize_payload(
        _get_controller_diagnostic_info_impl(ps_code, query_text, lang), lang)


def diagnose_defect(element="", typ="", opisProblem="", ps_code=None, client=None,
                    vin=None, record_id=None, solution_id=None, lang="pl"):
    return _localize_payload(
        _diagnose_defect_impl(element, typ, opisProblem, ps_code, client, vin,
                              record_id, solution_id, lang), lang)


def trace_signal_net(ps_code, query, lang="pl"):
    return _localize_payload(_trace_signal_net_impl(ps_code, query, lang), lang)


def trace_circuit(ps_code, query, lang="pl"):
    return _localize_payload(_trace_circuit_impl(ps_code, query, lang), lang)


def get_ps_connectors(ps_code, search="", system_filter="", limit=100, offset=0, lang="pl"):
    return _localize_payload(
        _get_ps_connectors_impl(ps_code, search, system_filter, limit, offset, lang), lang)


def assistant_list(ps_code, query, lang="pl"):
    return _localize_payload(_assistant_list_impl(ps_code, query, lang), lang)


def get_ps_fuses(ps_code, search="", limit=100, offset=0, lang="pl"):
    return _localize_payload(_get_ps_fuses_impl(ps_code, search, limit, offset, lang), lang)


def get_ps_relays(ps_code, search="", limit=100, offset=0, lang="pl"):
    return _localize_payload(_get_ps_relays_impl(ps_code, search, limit, offset, lang), lang)


def get_bom_catalog(query="", supplier="", category="", ps_code="", has_image="",
                    limit=100, offset=0, lang="pl"):
    return _localize_payload(
        _get_bom_catalog_impl(query, supplier, category, ps_code, has_image,
                              limit, offset, lang), lang)


def find_bom_components_for_devices(device_codes, ps_code=None, lang="pl"):
    return _localize_payload(
        _find_bom_components_for_devices_impl(device_codes, ps_code, lang), lang)


