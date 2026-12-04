"""Read-only staging inventory. Serve from the existing app container via stdin."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row


def inspect(conn, schema, novel):
    db = conn.execute("SELECT current_database() AS database, current_setting('transaction_read_only') AS read_only").fetchone()
    if db["read_only"] != "on":
        raise RuntimeError("A read-only PostgreSQL transaction is required")
    columns = {table: set() for table in ("translation_jobs", "translation_job_items")}
    for row in conn.execute("""SELECT table_name, column_name FROM information_schema.columns
        WHERE table_schema = %s AND table_name IN ('translation_jobs', 'translation_job_items')""", (schema,)):
        columns[row['table_name']].add(row['column_name'])
    report = {**db, "schema": schema, "novel_id": novel,
              "settings_json_present": "settings_json" in columns["translation_jobs"],
              "queue_tables_visible": {name: bool(fields) for name, fields in columns.items()}}
    jobs, items = (sql.Identifier(schema, name) for name in ("translation_jobs", "translation_job_items"))
    if all(columns.values()):
        report["recent_jobs"] = conn.execute(sql.SQL("""SELECT j.id, j.status, j.model, j.total_items,
             j.estimated_cost, j.actual_cost, j.max_total_budget, j.max_per_chapter_budget, j.created_at,
             (SELECT count(*) FROM {items} i WHERE i.job_id = j.id) AS actual_items,
             (SELECT count(DISTINCT i.chapter_number) FROM {items} i WHERE i.job_id = j.id) AS distinct_chapters
             FROM {jobs} j WHERE j.novel_id = %s ORDER BY j.created_at DESC, j.id DESC LIMIT 10
        """).format(items=items, jobs=jobs), (novel,)).fetchall()
        report["orphan_items"] = conn.execute(sql.SQL("""SELECT count(*) AS n FROM {items} i
             LEFT JOIN {jobs} j ON j.id = i.job_id WHERE i.novel_id = %s AND j.id IS NULL
        """).format(items=items, jobs=jobs), (novel,)).fetchone()["n"]
    fingerprints = {}
    for table, key in (("chapters", ["chapter_number"]), ("chapter_editions", ["chapter_number", "language", "edition_key"])):
        query = sql.SQL("SELECT to_jsonb(t)::text AS snapshot FROM {} t WHERE novel_id = %s ORDER BY {}").format(
            sql.Identifier(schema, table), sql.SQL(", ").join(map(sql.Identifier, key)))
        digest = sha256()
        count = 0
        for row in conn.execute(query, (novel,)):
            digest.update(row["snapshot"].encode("utf-8") + b"\n")
            count += 1
        fingerprints[table] = {"count": count, "sha256": digest.hexdigest()}
    report["library_fingerprints"] = fingerprints
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expect-schema", required=True)
    parser.add_argument("--novel", required=True)
    args = parser.parse_args()
    schema = os.environ.get("DB_SCHEMA")
    if args.expect_schema != schema:
        parser.error("This container does not use the expected staging schema.")
    dsn = Path("/run/secrets/iagt_database_url").read_text().strip()
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        print(json.dumps(inspect(conn, schema, args.novel), indent=2, default=str))


if __name__ == "__main__":
    main()
