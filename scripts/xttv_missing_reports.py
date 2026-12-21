"""List or import XTTV reports missing in the database.

Default is a dry run: it only reads the database and lists what XTTV has. ``--apply`` imports.
"""
from __future__ import annotations

import argparse
import json

from app.xttv_ledger_import import import_missing_reports


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="wirklich importieren")
    args = parser.parse_args()
    result = import_missing_reports(dry_run=not args.apply)
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0 if result["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
