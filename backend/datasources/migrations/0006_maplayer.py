from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [("datasources", "0005_schemacolumn_embedding")]

    operations = [
        migrations.CreateModel(
            name="MapLayer",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=200)),
                ("source", models.CharField(blank=True, max_length=300,
                                            help_text="Where the boundaries came from (file name or URL).")),
                ("geojson", models.JSONField(help_text="A GeoJSON FeatureCollection.")),
                ("name_properties", models.JSONField(blank=True, default=list,
                                                     help_text="Feature properties that hold text names (filled automatically).")),
                ("feature_count", models.IntegerField(default=0)),
                ("is_active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={"db_table": "datasources_map_layer"},
        ),
    ]
