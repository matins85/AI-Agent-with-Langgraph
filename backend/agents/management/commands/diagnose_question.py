"""Walk ONE question through the data path and show where it goes wrong.

    python manage.py diagnose_question "how many facilities are in Gaya" --user you@example.com

Shows: the sources this user can use (and whether they are synced and
searchable), which tables matched and why, which source was chosen, the
query written, and what running it returned.
"""
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db.models import Q


class Command(BaseCommand):
    help = "Trace one question through table matching, source choice, query writing and execution."

    def add_arguments(self, parser):
        parser.add_argument("question")
        parser.add_argument("--user", help="username or email (default: first superuser)")

    def handle(self, *args, **o):
        from datasources.models import DataSource, SchemaTable
        from agents.rag.vector import find_relevant_tables
        from agents.rag.source_choice import rank_sources, sources_to_try
        from agents.rag.sql import generate_sql, execute_sql

        User = get_user_model()
        if o["user"]:
            user = User.objects.filter(Q(username=o["user"]) | Q(email=o["user"])).first()
        else:
            user = User.objects.filter(is_superuser=True).first()
        if not user:
            self.stdout.write("User not found.")
            return
        q = o["question"]
        out = self.stdout.write
        out(f"\nQuestion: {q}\nUser: {user}\n")

        out("1) Data sources this user can use")
        dss = DataSource.objects.filter(Q(allowed_users__isnull=True) | Q(allowed_users=user)).distinct()
        if not dss:
            out("   NONE — the user has no access to any data source.")
        for ds in dss:
            tables = SchemaTable.objects.filter(datasource=ds)
            n, emb = tables.count(), tables.filter(embedding__isnull=False).count()
            desc = tables.exclude(description="").count()
            out(f"   - {ds.name} [{ds.type}] active={ds.is_active} "
                f"connection={ds.last_connection_status or '?'} last_sync={ds.last_schema_sync or 'never'}")
            out(f"       tables={n}  searchable(embedded)={emb}  described={desc}")
            if n == 0:
                out("       ! No tables recorded: the sync found nothing or failed. Check host/port/"
                    "database name and run a sync.")
            elif emb < n:
                out(f"       ! {n - emb} tables have no embedding (they are matched by words only "
                    f"until repaired; a repair job is queued automatically).")

        out("\n2) Tables matched to the question")
        tables = find_relevant_tables(q, limit=8, user_id=user.id)
        if not tables:
            out("   NONE matched — the agent cannot write a query, so it says it doesn't know.")
            return
        for t in tables:
            out(f"   {t['score']}  {t['datasource_name']} :: {t['schema']}.{t['table']}  "
                f"({t.get('row_count') or 0} rows)  {(t.get('description') or '')[:70]}")

        out("\n3) Source choice")
        ranked = rank_sources(q, tables)
        for r in ranked:
            out(f"   {r['score']}  {r['name']}  {', '.join(r['reasons'])}")
        picks = sources_to_try(ranked)
        out("   -> trying: " + ", ".join(p["name"] for p in picks))

        for p in picks:
            out(f"\n4) Query for {p['name']}")
            plan = generate_sql(q, datasource_ids=[p["datasource_id"]], tables=p["tables"][:5])
            if plan.get("needs_clarification"):
                out(f"   Asks the user about \"{plan.get('term')}\" options={plan.get('options')}")
                continue
            if not plan.get("success"):
                out(f"   FAILED to write a query: {plan.get('error')}")
                if plan.get("raw"):
                    out(f"   model said: {plan['raw'][:300]}")
                continue
            out("   " + plan["sql"].replace("\n", "\n   "))
            res = execute_sql(plan["datasource_id"], plan["sql"], limit=10000)
            if not res.get("success"):
                out(f"   RUN FAILED: {res.get('error')}")
            else:
                out(f"   rows: {res.get('rowcount')}")
                for row in (res.get("rows") or [])[:3]:
                    out(f"     {row}")
        out("")
