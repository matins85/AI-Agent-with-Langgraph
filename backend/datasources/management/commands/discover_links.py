"""Find how tables connect (verified against the data) and print them.

    python manage.py discover_links
    python manage.py discover_links --datasource <id>
"""
from django.core.management.base import BaseCommand

from datasources.models import DataSource, SchemaTable
from datasources.relationships import discover_relationships


class Command(BaseCommand):
    help = "Discover and store verified links between tables/collections."

    def add_arguments(self, parser):
        parser.add_argument("--datasource")

    def handle(self, *args, **o):
        qs = DataSource.objects.filter(is_active=True)
        if o["datasource"]:
            qs = qs.filter(pk=o["datasource"])
        for ds in qs:
            try:
                res = discover_relationships(ds)
            except Exception as exc:
                self.stdout.write(f"{ds.name}: failed ({exc})")
                continue
            self.stdout.write(f"\n{ds.name}: {res.get('checked')} checked, {res.get('found')} links")
            for t in SchemaTable.objects.filter(datasource=ds).order_by("table_name"):
                for l in (t.intelligence or {}).get("relationships") or []:
                    self.stdout.write(f"  {t.table_name}.{l['column']} -> {l['to_table']}.{l['to_column']}"
                                      f"  ({int(l['match'] * 100)}% match{', declared' if l.get('declared') else ''})")
