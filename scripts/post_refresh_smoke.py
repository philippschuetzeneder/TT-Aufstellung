"""Fast post-refresh checks (DB only, no XTTV requests). Used by weekly-data-refresh-prod.sh."""
from __future__ import annotations

import json
import sys

from app.data_refresh_service import external_ids_needing_rc_after_match
from app.xttv_ledger_import import database_status


def main() -> int:
    status = database_status()
    stale_rc = external_ids_needing_rc_after_match()
    errors: list[str] = []
    if status["problem"]:
        errors.append(status["problem"])
    if stale_rc:
        errors.append(f"{len(stale_rc)} Spieler mit RC älter als letztes Spiel")
    print(json.dumps(
        {"ok": not errors, **status, "rc_stale_after_match": len(stale_rc)},
        ensure_ascii=False, indent=2,
    ))
    for error in errors:
        print(error, file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
