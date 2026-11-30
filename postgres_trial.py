"""Copy a saved studio queue to an isolated PostgreSQL trial and inspect its progress."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time
from threading import Barrier
from uuid import uuid4


SCHEMA = Path(__file__).parent / "cloud" / "postgres_trial.sql"
TABLES = ("task", "dependency", "project_task", "project_task_label", "control", "request_usage", "quota_hold")
JSON_COLUMNS = {"payload", "result"}


def source_tables(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        source.execute("BEGIN")
        for table in TABLES:
            rows = source.execute(f"SELECT * FROM {table}")
            columns = [field[0] for field in rows.description]
            yield table, columns, rows


def import_snapshot(connection, path):
    from psycopg import sql
    from psycopg.types.json import Jsonb

    counts = {}
    with connection.transaction(), connection.cursor() as cursor:
        cursor.execute(SCHEMA.read_text(encoding="utf-8"), prepare=False)
        cursor.execute("LOCK TABLE studio_trial.task IN ACCESS EXCLUSIVE MODE")
        if cursor.execute("SELECT EXISTS (SELECT 1 FROM studio_trial.task)").fetchone()[0]:
            raise ValueError("This trial already contains a snapshot. Use a fresh trial database.")
        for table, columns, rows in source_tables(path):
            header = sql.SQL("COPY studio_trial.{} ({}) FROM STDIN").format(
                sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, columns))
            )
            counts[table] = 0
            with cursor.copy(header) as copy:
                for row in rows:
                    copy.write_row([
                        Jsonb(json.loads(value)) if column in JSON_COLUMNS and value is not None else value
                        for column, value in zip(columns, row, strict=True)
                    ])
                    counts[table] += 1
    return counts


def progress(connection, project):
    from psycopg.rows import dict_row

    with connection.cursor(row_factory=dict_row) as cursor:
        counts = cursor.execute(
            "SELECT kind, state, tasks, last_activity FROM studio_trial.project_progress "
            "WHERE project = %s ORDER BY kind, state", (project,),
        ).fetchall()
        active = cursor.execute(
            "SELECT id, kind, worker, label, progress, updated FROM studio_trial.active_tasks "
            "WHERE project = %s ORDER BY updated DESC LIMIT 20", (project,),
        ).fetchall()
        return {"counts": counts, "active": active}


def verify_parallel_claims(connection, dsn):
    import psycopg

    kind = "trial_check_" + uuid4().hex
    ids = [kind + suffix for suffix in ("_a", "_b")]
    try:
        with connection.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO studio_trial.task(id,kind,payload,due,updated) VALUES (%s,%s,'{}',0,0)",
                [(task_id, kind) for task_id in ids],
            )
        with psycopg.connect(dsn, connect_timeout=10, prepare_threshold=None, autocommit=True) as second:
            second.execute("SET statement_timeout = '8s'")
            with connection.transaction():
                first = connection.execute(
                    "SELECT id,lease FROM studio_trial.claim('probe-a',ARRAY[%s])", (kind,),
                ).fetchone()
                other = second.execute(
                    "SELECT id,lease FROM studio_trial.claim('probe-b',ARRAY[%s])", (kind,),
                ).fetchone()
                if not first or not other or {first[0], other[0]} != set(ids):
                    raise RuntimeError("Parallel workers did not claim distinct trial jobs.")

            barrier = Barrier(2, timeout=10)

            def reserve(db, claim):
                barrier.wait()
                return db.execute(
                    "SELECT studio_trial.reserve_request(%s,%s,'probe','shared',%s,'probe-day',1,10)",
                    (*claim, kind),
                ).fetchone()[0]

            with ThreadPoolExecutor(max_workers=2) as pool:
                pending = [pool.submit(reserve, conn, claim)
                           for conn, claim in ((connection, first), (second, other))]
                reservations = [future.result(timeout=20) for future in pending]
            if sum(value is not None for value in reservations) != 1:
                raise RuntimeError("The quota test expected exactly one reservation.")
            winner = next(i for i, value in enumerate(reservations) if value)
            claims = (first, other)
            if not connection.execute(
                "SELECT studio_trial.settle_request(%s,%s,%s,'429',NULL,NULL)",
                (*claims[winner], reservations[winner]),
            ).fetchone()[0]:
                raise RuntimeError("The trial could not settle its reservation.")
            held = connection.execute(
                "SELECT studio_trial.reserve_request(%s,%s,'probe','shared',%s,'probe-day',10,20)",
                (*claims[1-winner], kind),
            ).fetchone()[0]
            if held is not None:
                raise RuntimeError("A provider cooldown allowed a second trial request.")
    finally:
        with connection.transaction():
            connection.execute("DELETE FROM studio_trial.request_usage WHERE model=%s", (kind,))
            connection.execute("DELETE FROM studio_trial.quota_hold WHERE model=%s", (kind,))
            connection.execute("DELETE FROM studio_trial.task WHERE id=ANY(%s)", (ids,))


def run_hosted_trial(path):
    import psycopg

    dsn = os.environ["STUDIO_TRIAL_DATABASE_URL"]
    with psycopg.connect(dsn, connect_timeout=10,
                         prepare_threshold=None, autocommit=True) as database:
        if not database.execute("SELECT to_regclass('studio_trial.task')").fetchone()[0]:
            import_snapshot(database, path)
        else:
            with database.transaction():
                database.execute(SCHEMA.read_text(encoding="utf-8"), prepare=False)
        database.execute("SET statement_timeout = '15s'")
        verify_parallel_claims(database, dsn)
        tasks = database.execute("SELECT count(*) FROM studio_trial.task").fetchone()[0]
        size = database.execute(
            "SELECT coalesce(sum(pg_total_relation_size(relid)),0)::bigint "
            "FROM pg_stat_user_tables WHERE schemaname='studio_trial'"
        ).fetchone()[0]
    summary = (f"Supabase trial has {tasks} tasks and uses {size:,} bytes for tables and indexes.\n"
               "Two connections claimed separate jobs and shared one request allowance. "
               "The cooldown prevented further requests in the same group.")
    print(summary, flush=True)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        Path(summary_path).write_text(summary + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--import-snapshot", type=Path)
    actions.add_argument("--progress", metavar="PROJECT_ID")
    parser.add_argument("--watch", action="store_true", help="Refresh progress while this command is open")
    args = parser.parse_args()
    if args.watch and not args.progress:
        parser.error("--watch requires --progress.")
    dsn = os.environ.get("STUDIO_TRIAL_DATABASE_URL")
    if not dsn:
        parser.error("Set STUDIO_TRIAL_DATABASE_URL privately before connecting.")
    import psycopg

    try:
        with psycopg.connect(dsn, connect_timeout=10, prepare_threshold=None, autocommit=True) as database:
            if args.import_snapshot:
                print(json.dumps(import_snapshot(database, args.import_snapshot), indent=2))
            else:
                previous = None
                while True:
                    current = progress(database, args.progress)
                    if current != previous:
                        print(json.dumps(current, indent=2), flush=True)
                    if not args.watch:
                        break
                    previous = current
                    time.sleep(15 if current["active"] else 60)
    except KeyboardInterrupt:
        pass
