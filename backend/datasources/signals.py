"""When a data source made from an uploaded dump is deleted, its restored
database is removed too (in the background)."""
from django.db.models.signals import post_delete
from django.dispatch import receiver

from .models import DataSource


@receiver(post_delete, sender=DataSource)
def drop_restored_database_on_delete(sender, instance, **kwargs):
    opts = instance.extra_options or {}
    engine, name = opts.get("restored_engine"), opts.get("restored_name")
    if engine and name:
        from .tasks import drop_restored_database
        drop_restored_database.delay(engine, name)
