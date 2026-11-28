"""Mutation planner + executor with human-in-the-loop approval."""
from __future__ import annotations
from typing import Dict, Any

from django.conf import settings

from conversations.models import ApprovalRequest
from agents.rag.sql import generate_sql, execute_sql
from ._emit import run_node, emit_tool_call


def mutation_planner(state: Dict[str, Any]) -> Dict[str, Any]:
    """Generate the mutation SQL + preview affected rows, then create an ApprovalRequest."""
    def _work(s):
        question = s.get("reformulated_message") or s.get("raw_message", "")
        plan = generate_sql(question, mode="write")
        if not plan.get("success"):
            return {"mutation_plan": plan, "needs_approval": False}

        # Dry-run to preview impact
        dry = execute_sql(
            plan["datasource_id"],
            plan["sql"],
            dry_run=True,
        )
        emit_tool_call(s, "mutation_dry_run",
                       {"sql": plan["sql"]},
                       {"estimated_rowcount": dry.get("estimated_rowcount")})

        approval = ApprovalRequest.objects.create(
            message_id=s["message_id"],
            action_type=plan["operation"],
            target=plan.get("datasource_name", "") + ":" + ",".join(plan.get("tables_used", [])),
            planned_query=plan["sql"],
            affected_rows_preview=[],  # TODO: SELECT WHERE to show rows
            estimated_affected_count=dry.get("estimated_rowcount"),
            status="pending",
        )

        # Signal to the frontend that approval is required
        s.setdefault("events", []).append({
            "type": "approval_required",
            "approval_id": str(approval.id),
            "action_type": plan["operation"],
            "target": approval.target,
            "planned_query": plan["sql"],
            "estimated_affected_count": dry.get("estimated_rowcount"),
        })

        return {
            "mutation_plan": plan,
            "approval_id": str(approval.id),
            "needs_approval": True,
            "estimated_rowcount": dry.get("estimated_rowcount"),
        }

    return run_node("mutation_planner",
                    "Planning the change (dry-run)",
                    _work, state)


def execute_mutation(state: Dict[str, Any]) -> Dict[str, Any]:
    """Execute a mutation once the ApprovalRequest status becomes 'approved'."""
    def _work(s):
        approval_id = s.get("approval_id")
        if not approval_id:
            return {"mutation_result": {"success": False, "error": "No approval id"}}
        try:
            approval = ApprovalRequest.objects.get(pk=approval_id)
        except ApprovalRequest.DoesNotExist:
            return {"mutation_result": {"success": False, "error": "Approval not found"}}

        if approval.status != "approved":
            return {"mutation_result": {"success": False,
                                        "error": f"Approval status is {approval.status}"}}

        sql_to_run = approval.user_edit or approval.planned_query
        result = execute_sql(
            s["mutation_plan"]["datasource_id"],
            sql_to_run,
            limit=10,
        )
        from django.utils import timezone
        approval.status = "executed" if result.get("success") else "failed"
        approval.execution_result = result
        approval.resolved_at = timezone.now()
        approval.save()
        return {"mutation_result": result}

    return run_node("execute_mutation",
                    "Executing the approved change",
                    _work, state)
