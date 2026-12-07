"""Build meaning fingerprints for tables and columns (names, meanings, values).

    python manage.py index_columns            # only what's missing
    python manage.py index_columns --force    # rebuild everything
"""
from django.core.management.base import BaseCommand

from datasources.column_index import embed_table, index_columns
from datasources.models import DataSource, SchemaTable


class Command(BaseCommand):
    help = "Fingerprint tables and columns so questions map to the right data."

    def add_arguments(self, parser):
        parser.add_argument("--force", action="store_true")
        parser.add_argument("--datasource")

    def handle(self, *args, **o):
        qs = DataSource.objects.filter(is_active=True)
        if o["datasource"]:
            qs = qs.filter(pk=o["datasource"])
        for ds in qs:
            n_cols = 0
            tables = list(SchemaTable.objects.filter(datasource=ds))
            for t in tables:
                if o["force"] or t.embedding is None:
                    embed_table(t)
                n_cols += index_columns([t], force=o["force"])
            self.stdout.write(f"{ds.name}: {len(tables)} tables, {n_cols} columns fingerprinted")
