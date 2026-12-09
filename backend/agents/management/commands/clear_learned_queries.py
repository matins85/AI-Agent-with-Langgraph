"""Remove saved past queries that are reused as examples for new questions.

    python manage.py clear_learned_queries          # show how many there are
    python manage.py clear_learned_queries --yes    # delete them

They were saved automatically whenever a query returned rows (right or
wrong). Clearing the answer cache or chat history does NOT remove them.
"""
from django.core.management.base import BaseCommand

from agents.models import LearnedQuery


class Command(BaseCommand):
    help = "Show or delete saved past queries used as examples."

    def add_arguments(self, parser):
        parser.add_argument("--yes", action="store_true", help="Actually delete them.")

    def handle(self, *args, **o):
        qs = LearnedQuery.objects.all()
        n = qs.count()
        for lq in qs.order_by("-id")[:15]:
            self.stdout.write(f"  - {lq.question[:90]}")
        if not o["yes"]:
            self.stdout.write(f"{n} saved past queries. Run again with --yes to delete them.")
            return
        qs.delete()
        self.stdout.write(f"Deleted {n} saved past queries.")
