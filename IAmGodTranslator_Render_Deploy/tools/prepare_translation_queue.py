"""Check or add the existing translation-queue compatibility columns."""

import argparse
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import Database


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Add only the missing translation-queue columns.")
    args = parser.parse_args()
    if not os.getenv("DATABASE_URL") or not os.getenv("DB_SCHEMA"):
        parser.error("Set the approved DATABASE_URL and DB_SCHEMA explicitly.")
    db = Database()
    if db.config.backend != "postgres":
        parser.error("This operator check expects a PostgreSQL database.")
    try:
        affected = db.prepare_translation_queue(apply=args.apply)
    except Exception as exc:
        print(json.dumps({"ok": False, "error_type": type(exc).__name__, "sqlstate": getattr(exc, "sqlstate", None)}))
        return 1
    ready = args.apply or not any(affected.values())
    print(json.dumps({"ok": ready, "schema": db.config.schema,
                      "added_columns" if args.apply else "missing_columns": affected}))
    return 0 if ready else 2


if __name__ == "__main__":
    sys.exit(main())
