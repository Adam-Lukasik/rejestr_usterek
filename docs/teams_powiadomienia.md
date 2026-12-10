# Powiadomienia Teams — System Zgłoszeń

System Zgłoszeń wysyła powiadomienia na webhooki **Power Automate** (zalecane)
skonfigurowane per osoba i per dział. Legacy „Office 365 Connectors" są
wygaszane przez Microsoft — nie używać.

## Konfiguracja flow w Power Automate (jeden raz, ~5 min)

1. W Teams przejdź do kanału lub czatu, na który mają trafiać powiadomienia
   (albo w Power Automate: **make.powerautomate.com**).
2. Utwórz flow z wyzwalaczem **„When a Teams webhook request is received"**.
3. Kto może wywołać: zwykle „Anyone" (URL i tak jest tajny) — zgodnie z polityką IT.
4. Dodaj akcję **„Post card in a chat or channel"** (albo „Post message"):
   - kanał/czat docelowy,
   - treść adaptive card / tekst z pól JSON-a, np.:
     `@{triggerBody()?['text']}` oraz link `@{triggerBody()?['url']}`.
5. Po zapisie skopiuj **URL webhooka** z wyzwalacza.

## Gdzie wkleić URL w aplikacji

- **Osoba** — panel „Adm. zgłoszeń" → zakładka „Użytkownicy zgłoszeń" → przycisk
  przy użytkowniku w kolumnie Teams (✔). Przycisk ⚡ wysyła test.
- **Dział** — zakładka „Działy" → edycja działu → pole „Webhook Teams działu"
  + checkbox „Powiadom o nowych zgłoszeniach w dziale".
- **Publiczny URL serwera** — na dole zakładki „Działy". Potrzebny, żeby linki
  w kartach (`#ticket=<id>`) otwierały aplikację — wpisać adres, pod którym
  serwer jest dostępny z sieci (np. `http://192.168.0.50:5050`).

## Zdarzenia i format (płaski JSON)

```json
{
  "type": "ticket_assigned | ticket_new_in_dept | tickets_overdue_digest | webhook_test",
  "number": "ZAD-2026-0007",
  "title": "…",
  "ticket_type": "zadanie",
  "status": "new",
  "priority": "high",
  "department": "jakosc",
  "project_ps": "PS012732",
  "assignee": "Jan Kowalski",
  "due_date": "2026-12-20",
  "actor": "Anna Nowak",
  "url": "http://serwer:5050/#ticket=<id>",
  "text": "Gotowa treść po polsku"
}
```

- **ticket_assigned** — do wykonawcy przy przydzieleniu/zmianie wykonawcy.
- **ticket_new_in_dept** — na webhook działu, tylko gdy zaznaczono „Powiadom o nowych".
- **tickets_overdue_digest** — raz dziennie (po 7:00) per wykonawca mający
  zaległe zgłoszenia; dodatkowo pole `tickets` (lista) i `count`.
- **webhook_test** — z przycisku testu w panelu.

Wysyłka jest asynchroniczna (kolejka + retry ×3) — błędny webhook nie spowalnia API.
