"""Show what happened behind recent answers, to compare a right and a wrong one.

    python manage.py show_traces            # last 5 answers
    python manage.py show_traces -n 10
    python manage.py show_traces --question "<words>"   # answers to matching questions
"""
from django.core.management.base import BaseCommand

from conversations.models import Message, MessageRole


class Command(BaseCommand):
    help = "Print the decision trace saved with recent answers."

    def add_arguments(self, parser):
        parser.add_argument("-n", type=int, default=5)
        parser.add_argument("--question", default="")

    def handle(self, *args, **o):
        qs = Message.objects.filter(role=MessageRole.ASSISTANT).exclude(scores={}).order_by("-created_at")
        if o["question"]:
            qs = qs.filter(original_query__icontains=o["question"])
        shown = 0
        for m in qs[:200]:
            trace = (m.scores or {}).get("trace")
            if not trace:
                continue
            self.stdout.write(f"\n=== {m.created_at:%Y-%m-%d %H:%M:%S}  Q: {m.original_query[:120]}")
            for t in trace:
                self.stdout.write(f"   - {t}")
            self.stdout.write(f"   answer: {' '.join((m.content or '').split())[:200]}")
            shown += 1
            if shown >= o["n"]:
                break
        if not shown:
            self.stdout.write("No traced answers yet (traces are saved for answers made after this update).")
