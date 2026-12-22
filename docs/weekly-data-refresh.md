# Wöchentliches Daten-Update (Prod)

Stand: Dezember 2026

## Zeitplan

| | |
|---|---|
| **Rhythmus** | Montag, **04:00** (`Europe/Vienna`) |
| **Erster Lauf** | **5. Oktober 2026** (Montag) |
| **Sommerpause** | Vor dem 5.10.2026 passiert auf Prod **nichts** |

Die Saison wechselt jedes Jahr am 5. Oktober von selbst (`get_target_seasons()`).

## Ablauf

1. Cron auf dem VPS startet `scripts/weekly-data-refresh-prod.sh`
2. Skript prüft Sommerpause (`DATA_REFRESH_NOT_BEFORE`, Standard `2026-10-05`)
3. Im App-Container: `run_data_refresh()` — fehlende Spielberichte laden (siehe [Match-Suche](#match-suche)); RC für Spieler aus neuen Berichten und mit veraltetem RC; [Kontrolle der RC-Zuordnung](#rc-zuordnung); Analysis-Cache
4. Bei neuen Daten: `docker compose -f docker-compose.prod.yml restart app`
5. **Eine Report-E-Mail** an `p.schuetzeneder@gmail.com` (Status grün/rot, alle Kennzahlen + JSON-Anhang im Body)

## Match-Suche

Seit Ende November 2026 liegt `index.php` (Ligaindex, Spielpläne) hinter einer Cloudflare-Bot-Prüfung.
Sie wird nicht umgangen. Der Import (`backend/app/xttv_ledger_import.py`) braucht diese Seiten nicht mehr:

- XTTV nummeriert die Spiele jeder Liga als zusammenhängenden MEID-Block für die ganze Saison. Die Blöcke ergeben sich aus den schon importierten Spielen.
- Je Liga werden alle fehlenden MEIDs abgefragt, bis zwei Runden (10 IDs) hintereinander keinen Bericht haben. Nach der letzten Liga geht es weiter, bis 25 IDs leer sind.
- Fehlende Berichte bleiben in `xttv_meid_ledger` **offen** und werden jede Woche wieder abgefragt, auch über die Winterpause. Seiten in unbekanntem Format nach 6 Läufen nur noch monatlich. Fremde Berichte (3er-Mannschaften, andere Bewerbe) werden gemerkt und nicht erneut geladen.
- Bereits importierte Spiele werden weder abgefragt noch verändert.

Der Lauf ist **rot** bei Bot-Prüfung, Ladefehlern, unbekannten Seiten oder wenn mitten in der Saison (12.10.–14.12., 2.2.–31.3.) das neueste Spiel älter als 16 Tage ist.

**Saisonstart:** Neue Ligen findet der Import selbst. Im Oktober und November fragt er im Bereich hinter der Vorsaison jede vierte MEID ab (der erste Lauf dauert dadurch rund eine Stunde), im Jänner und Februar nur hinter der letzten bekannten Liga (zweite Durchgänge). Mit den echten Nummern der Saisonen 2024/25 bis 2026/27 nachgestellt.

Fehlende Berichte nur auflisten bzw. importieren (im App-Container):

```bash
python scripts/xttv_missing_reports.py           # Probelauf, schreibt nichts
python scripts/xttv_missing_reports.py --apply
```

## Backup

`deploy/tt-aufstellung-db-backup.cron` sichert die Datenbank täglich um 03:00 nach `/var/backups/tt-aufstellung` (14 Stände).

## RC-Zuordnung

Viele Spieler haben Namensvettern. Ratings Central trägt je Ligawoche ein Ereignis ein, das richtige Profil hat also Einträge genau in den Wochen, in denen der Spieler auf XTTV gespielt hat (`backend/app/rc_identity.py`).

- Neue Spieler werden nur so zugeordnet, nie geraten.
- Jeder Lauf prüft alle bestehenden Zuordnungen und nennt falsche im Bericht (`rc_identity`).
- Mit `RC_AUTO_RELINK=1` in der `.env` werden eindeutige Fälle gleich korrigiert.

## Prod-Installation

Auf dem VPS (`/opt/tt-aufstellung`), nach Deploy:

```bash
sudo bash scripts/install-weekly-refresh-cron.sh
```

Manueller Test (Dry-Run der Sommerpause — sollte sofort exit 0 mit „skipped“):

```bash
DATA_REFRESH_NOT_BEFORE=2026-10-05 bash scripts/weekly-data-refresh-prod.sh
```

Nach dem 5.10.2026 (oder mit überschriebenem Datum zum Testen):

```bash
DATA_REFRESH_NOT_BEFORE=2026-01-01 bash scripts/weekly-data-refresh-prod.sh
```

## Prod-Umgebungsvariablen (`.env`)

```env
# Blockiert auch manuellen Refresh per API bis einschließlich 4.10.2026
DATA_REFRESH_NOT_BEFORE=2026-10-05

# Empfänger (dein privates Postfach)
REFRESH_REPORT_EMAIL_TO=p.schuetzeneder@gmail.com

# Absender: eigene Adresse vom VPS (Postfix), nicht Gmail
SMTP_HOST=172.19.0.1
SMTP_PORT=25
SMTP_USE_TLS=0
SMTP_USE_AUTH=0
SMTP_FROM=tt-aufstellung@tt-aufstellung.at
```

Postfix-Einrichtung auf dem VPS (einmalig):

```bash
sudo bash deploy/postfix/setup-postfix.sh
docker compose -f docker-compose.prod.yml up -d --build
```

Damit Gmail die Mails annimmt, in **Cloudflare** einen SPF-Eintrag setzen:

```
Typ: TXT   Name: @
Wert:  v=spf1 ip4:159.195.240.88 -all
```

SMTP-Test:

```bash
bash scripts/test-refresh-report-email.sh
```

Die E-Mail enthält:

- Status **OK** (grün) oder **FEHLER** (rot)
- XTTV: importiert / geprüft / Fehler / MEID-Bereich / importierte MEIDs
- RC: neu gemappt / RC-Historie importiert / Fehler
- Analysis-Cache, App-Neustart, Laufzeit
- vollständiges JSON am Ende

Ohne diese Variable ist der Refresh in der App **nicht** pausiert (nur das Shell-Skript hat weiterhin den Shell-Default `2026-10-05`).
