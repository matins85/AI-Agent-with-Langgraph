"""Backfill the `_row_id` column on every upload table that's missing it.

Older upload tables (created before we added the `_row_id BIGSERIAL
PRIMARY KEY` column in tabular_ingest.py) don't have it. The agent
assumes every upload table has `_row_id` and writes
`ORDER BY _row_id` into generated SQL — which crashes with
`column "_row_id" does not exist`.

This command walks every table in the `uploads` schema and adds
`_row_id BIGSERIAL` to any that's missing it (idempotent — tables
that already have it are skipped). Safe to run as many times as you
like. Uses the Django DB connection so there is no need to guess the
Postgres username or pass credentials.

Run it once after an upgrade:

    python manage.py fix_upload_tables

Or inside the docker dev stack:

    docker compose -f docker-compose.dev.yml exec web \\
        python manage.py fix_upload_tables
"""
from django.core.management.base import BaseCommand
from django.db import connection


UPLOADS_SCHEMA = "uploads"


class Command(BaseCommand):
    help = (
        "Add the _row_id column to any upload tables that are missing "
        "it so generated ORDER BY _row_id queries stop failing."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Report what would change without altering any table.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        with connection.cursor() as cur:
            # 1. Confirm the uploads schema exists at all.
            cur.execute(
                "SELECT schema_name FROM information_schema.schemata "
                "WHERE schema_name = %s",
                [UPLOADS_SCHEMA],
            )
            if not cur.fetchone():
                self.stdout.write(self.style.WARNING(
                    f"Schema '{UPLOADS_SCHEMA}' does not exist. "
                    f"No upload tables to fix."
                ))
                return

            # 2. Find every table in the uploads schema that lacks _row_id.
            cur.execute(
                """
                SELECT t.table_name
                FROM information_schema.tables t
                WHERE t.table_schema = %s
                  AND t.table_type = 'BASE TABLE'
                  AND NOT EXISTS (
                    SELECT 1
                    FROM information_schema.columns c
                    WHERE c.table_schema = t.table_schema
                      AND c.table_name = t.table_name
                      AND c.column_name = '_row_id'
                  )
                ORDER BY t.table_name
                """,
                [UPLOADS_SCHEMA],
            )
            missing = [row[0] for row in cur.fetchall()]

            if not missing:
                self.stdout.write(self.style.SUCCESS(
                    "All upload tables already have _row_id. Nothing to do."
                ))
                return

            self.stdout.write(
                f"{len(missing)} upload table(s) missing _row_id:"
            )
            for name in missing:
                self.stdout.write(f"  - {UPLOADS_SCHEMA}.{name}")

            if dry_run:
                self.stdout.write(self.style.WARNING(
                    "\nDry run — no changes made. "
                    "Rerun without --dry-run to apply."
                ))
                return

            # 3. Add _row_id to each. BIGSERIAL implicitly creates a
            #    sequence and auto-numbers existing rows.
            fixed = []
            failed = []
            for name in missing:
                # Quote the name to tolerate any legal identifier.
                qualified = f'"{UPLOADS_SCHEMA}"."{name}"'
                try:
                    cur.execute(
                        f'ALTER TABLE {qualified} '
                        f'ADD COLUMN IF NOT EXISTS _row_id BIGSERIAL'
                    )
                    fixed.append(name)
                    self.stdout.write(self.style.SUCCESS(
                        f"  + added _row_id to {name}"
                    ))
                except Exception as exc:
                    failed.append((name, str(exc)))
                    self.stdout.write(self.style.ERROR(
                        f"  ! failed on {name}: {exc}"
                    ))

            # 4. Summary.
            self.stdout.write("")
            self.stdout.write(self.style.SUCCESS(
                f"Fixed {len(fixed)} table(s)."
            ))
            if failed:
                self.stdout.write(self.style.ERROR(
                    f"Failed on {len(failed)} table(s). "
                    f"See errors above."
                ))
