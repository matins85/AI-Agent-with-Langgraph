"""Run schema enrichment now and print what happened per table.

    python manage.py enrich_schema                 # all data sources
    python manage.py enrich_schema --datasource 3  # one data source
    python manage.py enrich_schema --force         # redo already-enriched tables
    python manage.py enrich_schema --table <table_name> --force
"""
from django.core.management.base import BaseCommand

from datasources.models import DataSource, SchemaTable
from datasources.introspection.runner import (
    enrich_table_semantics, table_needs_enrichment, _enrichment_role,
)


class Command(BaseCommand):
    help = "Describe tables and columns with the LLM and show the result."

    def add_arguments(self, parser):
        parser.add_argument("--datasource", type=int)
        parser.add_argument("--table")
        parser.add_argument("--force", action="store_true")

    def handle(self, *args, **opts):
        self.stdout.write(f"Enrichment role: {_enrichment_role()}")
        qs = SchemaTable.objects.all()
        if opts["datasource"]:
            qs = qs.filter(datasource_id=opts["datasource"])
        if opts["table"]:
            qs = qs.filter(table_name=opts["table"])
        for t in qs.order_by("datasource_id", "table_name"):
            if not opts["force"] and not table_needs_enrichment(t):
                self.stdout.write(f"- {t.table_name}: already enriched")
                continue
            ok = enrich_table_semantics(t, force=opts["force"])
            t.refresh_from_db()
            info = (t.intelligence or {}).get("enrichment", {})
            described = t.columns.exclude(description="").count()
            total = t.columns.count()
            self.stdout.write(
                f"{'OK ' if ok else 'FAIL'} {t.table_name}: {info.get('status')} "
                f"{info.get('detail', '')}\n     {t.description or '(no description)'}\n"
                f"     columns described: {described}/{total}"
            )
