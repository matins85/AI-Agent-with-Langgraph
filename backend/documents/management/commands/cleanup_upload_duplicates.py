"""Remove duplicate copies of uploaded files left by earlier imports/syncs.

    python manage.py cleanup_upload_duplicates          # show what would change
    python manage.py cleanup_upload_duplicates --apply  # actually remove

A copy is only removed when it has the SAME columns and the SAME number of
rows as the copy being kept, so two different files that happen to share a
name are never merged. Also removes app-internal tables that an earlier
sync wrongly registered under the uploads data source.
"""
import re
from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db import connection

from datasources.models import SchemaTable
from documents.models import Document
from documents.tabular_ingest import (
    UPLOADS_SCHEMA, uploads_datasource, _ensure_uploads_scope, drop_upload_table,
)

_SUFFIX = re.compile(r"_[0-9a-f]{8}$")


class Command(BaseCommand):
    help = "Find and remove duplicate upload tables."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true",
                            help="Remove the duplicates (default only lists them).")

    def handle(self, *args, **opts):
        apply = opts["apply"]
        verb = "Removing" if apply else "Would remove"

        ds = uploads_datasource()
        if ds:
            if apply:
                _ensure_uploads_scope(ds)
            stray = SchemaTable.objects.filter(datasource=ds).exclude(schema_name=UPLOADS_SCHEMA)
            n = stray.count()
            if n:
                self.stdout.write(f"{verb} {n} app-internal table entries from the uploads source "
                                  f"(the tables themselves are untouched).")
                if apply:
                    stray.delete()

        with connection.cursor() as cur:
            cur.execute("""SELECT c.relname, c.oid FROM pg_class c
                           JOIN pg_namespace n ON n.oid = c.relnamespace
                           WHERE n.nspname = %s AND c.relkind = 'r'""", [UPLOADS_SCHEMA])
            tables = cur.fetchall()

        live_docs = {str(i) for i in Document.objects.values_list("id", flat=True)}
        registered = {st.table_name: st for st in SchemaTable.objects.filter(schema_name=UPLOADS_SCHEMA)}

        groups = defaultdict(list)
        for name, oid in tables:
            m = _SUFFIX.search(name)
            base = name[:m.start()] if m else name
            with connection.cursor() as cur:
                cur.execute("""SELECT column_name FROM information_schema.columns
                               WHERE table_schema=%s AND table_name=%s AND column_name <> '_row_id'
                               ORDER BY column_name""", [UPLOADS_SCHEMA, name])
                cols = tuple(r[0] for r in cur.fetchall())
                cur.execute(f'SELECT COUNT(*) FROM "{UPLOADS_SCHEMA}"."{name}"')
                rows = cur.fetchone()[0]
            st = registered.get(name)
            linked = bool(st and (st.intelligence or {}).get("document_id") in live_docs)
            groups[(base, cols, rows)].append({"name": name, "oid": oid, "linked": linked})

        removed = 0
        for (base, _cols, rows), copies in sorted(groups.items()):
            if len(copies) < 2:
                continue
            # Keep a copy linked to an existing document, else the newest.
            copies.sort(key=lambda c: (c["linked"], c["oid"]), reverse=True)
            keep, extra = copies[0], copies[1:]
            self.stdout.write(f"\n{base} ({rows} rows): keeping {keep['name']}")
            for c in extra:
                self.stdout.write(f"  {verb} {c['name']}")
                if apply:
                    drop_upload_table(c["name"])
                removed += 1

        self.stdout.write(f"\n{'Removed' if apply else 'Found'} {removed} duplicate table(s).")
        if not apply and removed:
            self.stdout.write("Run again with --apply to remove them. This cannot be undone.")
