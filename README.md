# TT-Aufstellung

Findet für vier Tischtennisspieler die Reihenfolge mit der höchsten Siegchance gegen den
nächsten Gegner. Live: <https://tt-aufstellung.at>

## Aufbau

| Ort | Inhalt |
|---|---|
| `*.html`, `src/ui/` | Oberfläche (Vanilla-JS-Module, kein Build) |
| `backend/app/web.py` | HTTP-Server: Seiten und `/api/…` |
| `backend/app/strength_engine.py` | Spielerstärke und Einzel-/Doppelchancen aus RC und Ergebnissen |
| `backend/app/lineup_model.py` | Wer beim Gegner spielt, in welcher Reihenfolge, mit welchen Doppeln |
| `backend/app/match_model.py` | Mannschaftsergebnis für alle 24 Reihenfolgen |
| `backend/app/lineup_analysis.py` | Antwort für die Oberfläche; `analysis_service.py` ist die Rückfallebene |
| `backend/app/xttv_ledger_import.py` | Sucht und importiert fehlende Spielberichte |
| `backend/app/rc_import.py`, `rc_identity.py` | RC-Werte laden, RC-Profile dem richtigen Spieler zuordnen |
| `backend/app/data_refresh_service.py` | Wöchentlicher Ablauf |
| `deploy/`, `scripts/` | Server, Zeitpläne, Hilfsskripte (`scripts/archiv` ist außer Betrieb) |

## Lokal starten

Ausführlich: [`docs/local-development.md`](docs/local-development.md)

```powershell
.\scripts\setup-local.ps1
.\scripts\clone-prod-db.ps1   # Produktionsdaten nur lesend klonen
.\scripts\start-dev.ps1
```

Oberfläche: <http://localhost:10000/>

## Tests

```powershell
cd backend
..\.venv\Scripts\python.exe -m pytest -q
```

## Betrieb

- Einspielen am Server: `bash scripts/_prod_deploy.sh`
- Wöchentliches Update, Montag 04:00: [`docs/weekly-data-refresh.md`](docs/weekly-data-refresh.md)
- Datenbank-Sicherung, täglich 03:00: `scripts/backup-prod-db.sh`
- Aufbau der XTTV-Seiten: [`docs/xttv-data-structure.md`](docs/xttv-data-structure.md)
