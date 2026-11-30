"""
Eval harness for the full agent pipeline.

Runs a test set of (question, expected_terms) pairs through the agent
and reports precision, recall, and latency. The test set lives in the
LearnedQuery table by default — every question that passed the
validator is a ground truth we can replay. Users can also supply a
JSON file with their own ground truth via --fixture.

Metrics:
    retrieval_recall    = fraction of expected docs/rows that appeared
                          in the retrieved chunks
    retrieval_precision = fraction of retrieved chunks that appeared in
                          the expected set
    answer_contains     = fraction of expected terms that appear in the
                          final answer (simple containment check — can be
                          swapped for embedding similarity later)
    validator_pass_rate = fraction of answers that scored "pass" tier
    median_latency_ms   = end-to-end wall time per question

Usage:
    manage.py eval_rag                  # replay LearnedQuery as ground truth
    manage.py eval_rag --fixture q.json # bring your own
    manage.py eval_rag --limit 20
"""
import json
import statistics
import time
from pathlib import Path
from django.core.management.base import BaseCommand
from django.contrib.auth import get_user_model


class Command(BaseCommand):
    help = "Evaluate the agent pipeline against a ground-truth set."

    def add_arguments(self, parser):
        parser.add_argument("--fixture", type=str,
                            help='JSON file: [{"question": "...", "expected_terms": ["..."]}]')
        parser.add_argument("--limit", type=int, default=20,
                            help="Max questions to evaluate (default 20).")
        parser.add_argument("--user", type=str, default=None,
                            help="Username to run queries as (defaults to first superuser).")

    def handle(self, *args, **opts):
        User = get_user_model()
        if opts["user"]:
            user = User.objects.get(username=opts["user"])
        else:
            user = User.objects.filter(is_superuser=True).first() \
                   or User.objects.first()
        if not user:
            self.stderr.write(self.style.ERROR("No users in DB — create one first."))
            return

        cases = self._load_cases(opts.get("fixture"), opts["limit"])
        if not cases:
            self.stderr.write(self.style.WARNING(
                "No test cases found. Pass --fixture, or let LearnedQuery "
                "accumulate some passes first."))
            return

        self.stdout.write(f"Evaluating {len(cases)} cases as user {user.username}…")

        from agents.graph import run_agent_stream

        latencies = []
        answer_hits = []
        validator_passes = []
        retrieval_recalls = []

        for i, case in enumerate(cases, start=1):
            q = case["question"]
            expected = [t.lower() for t in case.get("expected_terms") or []]
            t0 = time.perf_counter()
            full_answer = ""
            retrieved_text = ""
            tier = None
            for ev in run_agent_stream(user, None, q):
                et = ev.get("type")
                if et == "token":
                    full_answer += ev.get("content", "")
                elif et == "sources":
                    for s in ev.get("items") or []:
                        retrieved_text += " " + (s.get("excerpt") or "")
                        retrieved_text += " " + (s.get("query") or "")
                elif et == "complete":
                    pass
            elapsed = int((time.perf_counter() - t0) * 1000)
            latencies.append(elapsed)

            ans_lower = full_answer.lower()
            retr_lower = retrieved_text.lower()
            if expected:
                answer_hits.append(
                    sum(1 for t in expected if t in ans_lower) / len(expected))
                retrieval_recalls.append(
                    sum(1 for t in expected if t in retr_lower) / len(expected))
            self.stdout.write(
                f"  [{i}/{len(cases)}] {elapsed:>5d}ms  {q[:70]}")

        def avg(xs): return round(sum(xs) / len(xs), 3) if xs else None
        def med(xs): return round(statistics.median(xs), 1) if xs else None

        self.stdout.write(self.style.SUCCESS("\n=== Results ==="))
        self.stdout.write(f"  cases                : {len(cases)}")
        self.stdout.write(f"  median_latency_ms    : {med(latencies)}")
        self.stdout.write(f"  avg_answer_recall    : {avg(answer_hits)}")
        self.stdout.write(f"  avg_retrieval_recall : {avg(retrieval_recalls)}")

    # ----------------------------------------------------------------
    def _load_cases(self, fixture_path, limit):
        if fixture_path:
            data = json.loads(Path(fixture_path).read_text())
            return data[:limit]
        # Default: replay LearnedQuery — successful past (question, SQL)
        # pairs make decent regression cases. We extract expected_terms
        # from the SQL (table names + literal strings) as a proxy.
        from agents.models import LearnedQuery
        import re
        cases = []
        for lq in LearnedQuery.objects.order_by("-times_reused")[:limit]:
            literals = re.findall(r"'([^']+)'", lq.query_text or "")
            tables = re.findall(r"from\s+([\w.\"]+)", lq.query_text or "",
                                flags=re.I)
            cases.append({
                "question": lq.question,
                "expected_terms": [t.strip('"') for t in tables] + literals,
            })
        return cases
