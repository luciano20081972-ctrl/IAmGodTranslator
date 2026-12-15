"""Check translation-queue compatibility and restored IDs before execution."""

import argparse
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import Database, PLATFORM_BACKUP_TABLE_NAMES


def check_sequences(db: Database) -> dict[str, str]:
    """Check owned ID sequences on existing restore tables without consuming IDs."""
    from psycopg import sql

    issues = {}
    with db.connect() as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        for table in PLATFORM_BACKUP_TABLE_NAMES:
            qualified_table = db.table(table)
            if "id" not in db.columns(conn, table):
                if table == "translation_job_items":
                    issues[table] = "queue table or ID column unavailable"
                continue
            seq = conn.execute("""
                SELECT namespace.nspname, seq.relname, config.seqincrement, config.seqcache, config.seqmax, config.seqcycle
                FROM pg_catalog.pg_class AS seq
                JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = seq.relnamespace
                JOIN pg_catalog.pg_sequence AS config ON config.seqrelid = seq.oid
                WHERE seq.oid = pg_catalog.pg_get_serial_sequence(?, 'id')::regclass
            """, (qualified_table,)).fetchone()
            if seq is None:
                if table == "translation_job_items":
                    issues[table] = "owned ID sequence unavailable"
                continue
            if seq["seqincrement"] != 1 or seq["seqcache"] != 1 or seq["seqcycle"]:
                issues[table] = "nonstandard sequence; review manually"
                continue
            sequence_name = sql.Identifier(seq["nspname"], seq["relname"]).as_string()
            state = conn.execute(f"SELECT last_value, is_called FROM {sequence_name}").fetchone()
            next_id = state["last_value"] + int(state["is_called"])
            highest_id = conn.execute(f"SELECT MAX(id) AS highest FROM {qualified_table}").fetchone()["highest"]
            if next_id > seq["seqmax"]:
                issues[table] = "sequence exhausted"
            elif highest_id is not None and next_id <= highest_id:
                issues[table] = "next ID does not exceed highest restored ID"
    return issues


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Add only the missing translation-queue columns.")
    mode.add_argument("--check-sequences", action="store_true", help="Read-only check of restored application ID sequences.")
    parser.add_argument("--reading-progress", action="store_true", help="Check only the additive locator_json migration. Combine with --apply only after approval.")
    args = parser.parse_args()
    if args.reading_progress and args.check_sequences:
        parser.error("Select a single check.")
    if not os.getenv("DATABASE_URL") or not os.getenv("DB_SCHEMA"):
        parser.error("Set the approved DATABASE_URL and DB_SCHEMA explicitly.")
    db = Database()
    if db.config.backend != "postgres":
        parser.error("This operator check expects a PostgreSQL database.")
    try:
        if args.reading_progress:
            with db.connect() as conn:
                affected = db.prepare_reading_progress(conn, apply=args.apply)
        else:
            affected = check_sequences(db) if args.check_sequences else db.prepare_translation_queue(apply=args.apply)
    except Exception as exc:
        print(json.dumps({"ok": False, "error_type": type(exc).__name__, "sqlstate": getattr(exc, "sqlstate", None)}))
        return 1
    ready = args.apply or not any(affected.values())
    report_key = "sequence_issues" if args.check_sequences else ("added_columns" if args.apply else "missing_columns")
    print(json.dumps({"ok": ready, "schema": db.config.schema,
                      report_key: affected}))
    return 0 if ready else 2


if __name__ == "__main__":
    sys.exit(main())
