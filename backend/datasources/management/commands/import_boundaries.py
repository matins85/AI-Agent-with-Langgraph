"""Load area boundaries so maps can shade regions.

    # Open administrative boundaries from geoBoundaries (country ISO3 code + level):
    python manage.py import_boundaries --country <ISO3 code> --level ADM2

    # Or your own GeoJSON file:
    python manage.py import_boundaries --file /path/to/areas.geojson --name "My areas"

Levels: ADM0 = country, ADM1 = first-level areas, ADM2 = second-level, etc.
After loading, region names in your data are matched to these boundaries
automatically by comparing the actual names.
"""
import json

from django.core.management.base import BaseCommand, CommandError

from datasources.geo import import_geoboundaries, save_layer


class Command(BaseCommand):
    help = "Import map boundaries (geoBoundaries or a GeoJSON file)."

    def add_arguments(self, parser):
        parser.add_argument("--country", help="ISO3 country code, e.g. the one for your country")
        parser.add_argument("--level", default="ADM1", help="ADM0..ADM5")
        parser.add_argument("--file", help="path to a GeoJSON file")
        parser.add_argument("--name", help="name for a file layer")

    def handle(self, *args, **o):
        if o["file"]:
            with open(o["file"], encoding="utf-8") as f:
                data = json.load(f)
            layer = save_layer(o["name"] or o["file"].rsplit("/", 1)[-1], o["file"], data)
        elif o["country"]:
            try:
                layer = import_geoboundaries(o["country"], o["level"])
            except Exception as exc:
                raise CommandError(f"Could not import boundaries: {exc}")
        else:
            raise CommandError("Give --country and --level, or --file.")
        self.stdout.write(f"Saved layer '{layer.name}' with {layer.feature_count} areas; "
                          f"name properties: {layer.name_properties}")
