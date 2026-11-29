"""
Mutation planner + executor — a general human-in-the-loop system.

Any time the user asks for a change ("delete X", "update Y", "archive Z",
"clear old…"), this module figures out:

  (a) What ACTION they want (delete / update / insert / archive / disable / enable).
  (b) What TARGET it applies to:
        - document   — their uploaded files
        - datasource — their connected databases
        - conversation — their chat history
        - db_row     — rows inside a connected database table
        - unknown    — couldn't figure out
  (c) Whether the request is READY to execute, or needs CLARIFICATION:
        - specific enough → build an ApprovalRequest with a preview
        - too vague       → list candidates and ask which one
        - missing value   → ask what to change it to
        - unresolvable    → explain what's missing

Each target type has a Handler that knows how to:
    list_candidates(state)      → show the user what exists
    build_action(…)             → turn the user's request into a concrete action
    preview(action)             → show what WILL happen
    execute(approval) → result  → actually do it

Adding a new mutation target (e.g. "notification channel", "api key")
is a matter of writing a new Handler and registering it. The LangGraph
doesn't need to change.
"""
from __future__ import annotations
import json
import logging
import re
from typing import Dict, Any, List, Optional, Protocol

from django.db import transaction
from django.utils import timezone

from conversations.models import ApprovalRequest, Message
from ._emit import run_node, emit_tool_call

logger = logging.getLogger(__name__)


# ==========================================================================
# Handler protocol — one per target type
# ==========================================================================
class MutationHandler(Protocol):
    target_type: str

    def list_candidates(self, state: Dict[str, Any]) -> List[Dict[str, Any]]: ...
    def resolve_target(self, state: Dict[str, Any],
                       classification: Dict[str, Any]) -> Optional[Dict[str, Any]]: ...
    def preview(self, action_payload: Dict[str, Any]) -> Dict[str, Any]: ...
    def execute(self, approval: ApprovalRequest) -> Dict[str, Any]: ...


# ==========================================================================
# Handlers
# ==========================================================================
class DocumentHandler:
    target_type = "document"

    def list_candidates(self, state):
        from documents.models import Document
        qs = Document.objects.filter(user_id=state.get("user_id")).order_by("-created_at")[:20]
        return [{"id": str(d.id), "title": d.title, "status": d.status,
                 "chunks": d.chunk_count, "created_at": d.created_at.isoformat()}
                for d in qs]

    def resolve_target(self, state, classification):
        """Match the classification.target_hint to a specific document."""
        cands = self.list_candidates(state)
        hint = (classification.get("target_hint") or "").lower().strip()
        if not hint:
            return None

        # Exact title match wins
        for c in cands:
            if c["title"].lower() == hint:
                return c
        # Substring
        matches = [c for c in cands if hint in c["title"].lower()]
        if len(matches) == 1:
            return matches[0]
        # Number: "the first one", "number 2", "2"
        num = _parse_ordinal(hint)
        if num is not None and 1 <= num <= len(cands):
            return cands[num - 1]
        return None

    def preview(self, action_payload):
        return {"rows": [{"title": action_payload.get("title"),
                          "id": action_payload.get("id")}],
                "rowcount": 1}

    def execute(self, approval):
        from documents.models import Document
        payload = json.loads(approval.planned_query)
        try:
            doc = Document.objects.get(pk=payload["id"])
        except Document.DoesNotExist:
            return {"success": False, "error": "Document already gone", "operation": "delete"}

        file_field = doc.file
        doc.delete()
        if file_field and file_field.name:
            try:
                file_field.storage.delete(file_field.name)
            except Exception:
                pass
        return {"success": True, "operation": "delete", "rowcount": 1,
                "removed_title": payload.get("title")}


class DatasourceHandler:
    target_type = "datasource"

    def list_candidates(self, state):
        from datasources.models import DataSource
        qs = DataSource.objects.filter(is_active=True).order_by("-created_at")[:20]
        return [{"id": str(d.id), "name": d.name, "type": d.type,
                 "status": d.last_connection_status or "untested"}
                for d in qs]

    def resolve_target(self, state, classification):
        cands = self.list_candidates(state)
        hint = (classification.get("target_hint") or "").lower().strip()
        if not hint:
            return None
        for c in cands:
            if c["name"].lower() == hint:
                return c
        matches = [c for c in cands if hint in c["name"].lower()]
        if len(matches) == 1:
            return matches[0]
        num = _parse_ordinal(hint)
        if num is not None and 1 <= num <= len(cands):
            return cands[num - 1]
        return None

    def preview(self, action_payload):
        return {"rows": [{"name": action_payload.get("name"),
                          "type": action_payload.get("type"),
                          "id": action_payload.get("id")}],
                "rowcount": 1}

    def execute(self, approval):
        from datasources.models import DataSource
        payload = json.loads(approval.planned_query)
        action = payload.get("action", "delete")
        try:
            ds = DataSource.objects.get(pk=payload["id"])
        except DataSource.DoesNotExist:
            return {"success": False, "error": "Datasource already gone", "operation": action}

        if action == "delete":
            name = ds.name
            ds.delete()
            return {"success": True, "operation": "delete", "rowcount": 1, "removed_name": name}
        if action == "disable":
            ds.is_active = False
            ds.save(update_fields=["is_active"])
            return {"success": True, "operation": "disable", "rowcount": 1}
        if action == "enable":
            ds.is_active = True
            ds.save(update_fields=["is_active"])
            return {"success": True, "operation": "enable", "rowcount": 1}
        return {"success": False, "error": f"Unsupported action: {action}", "operation": action}


class ConversationHandler:
    target_type = "conversation"

    def list_candidates(self, state):
        from conversations.models import Conversation
        qs = Conversation.objects.filter(user_id=state.get("user_id"),
                                         is_archived=False).order_by("-updated_at")[:20]
        return [{"id": str(c.id), "title": c.title or "(untitled)",
                 "messages": c.messages.count(),
                 "updated_at": c.updated_at.isoformat()} for c in qs]

    def resolve_target(self, state, classification):
        cands = self.list_candidates(state)
        hint = (classification.get("target_hint") or "").lower().strip()
        if not hint:
            return None
        for c in cands:
            if c["title"].lower() == hint:
                return c
        matches = [c for c in cands if hint in c["title"].lower()]
        if len(matches) == 1:
            return matches[0]
        num = _parse_ordinal(hint)
        if num is not None and 1 <= num <= len(cands):
            return cands[num - 1]
        return None

    def preview(self, action_payload):
        return {"rows": [{"title": action_payload.get("title"),
                          "id": action_payload.get("id")}],
                "rowcount": 1}

    def execute(self, approval):
        from conversations.models import Conversation
        payload = json.loads(approval.planned_query)
        action = payload.get("action", "delete")
        try:
            conv = Conversation.objects.get(pk=payload["id"])
        except Conversation.DoesNotExist:
            return {"success": False, "error": "Conversation already gone", "operation": action}

        if action == "delete":
            title = conv.title
            conv.delete()
            return {"success": True, "operation": "delete", "rowcount": 1, "removed_title": title}
        if action == "archive":
            conv.is_archived = True
            conv.save(update_fields=["is_archived"])
            return {"success": True, "operation": "archive", "rowcount": 1}
        return {"success": False, "error": f"Unsupported action: {action}", "operation": action}


class DbRowHandler:
    """Fallback — rows in the user's connected database. Uses the existing
    SQL generate/execute pipeline."""
    target_type = "db_row"

    def list_candidates(self, state):
        # For DB rows we don't pre-list — the user's intent usually includes
        # the filter ("delete users where plan=trial"). If classification says
        # we need candidates, we run a SELECT built from the classification's
        # target_hint. See resolve_target below.
        return []

    def resolve_target(self, state, classification):
        from agents.rag.sql import generate_sql
        plan = generate_sql(
            state.get("reformulated_message") or state.get("raw_message", ""),
            mode="write",
        )
        if plan.get("success"):
            return {"plan": plan}
        return None

    def preview(self, action_payload):
        from agents.rag.sql import execute_sql
        plan = action_payload["plan"]
        sql = plan["sql"].strip().rstrip(";")
        upper = sql.upper()
        try:
            if upper.startswith("DELETE"):
                idx = upper.find("FROM")
                preview_sql = "SELECT * " + sql[idx:]
            elif upper.startswith("UPDATE"):
                set_idx = upper.find("SET")
                where_idx = upper.find("WHERE")
                if set_idx == -1 or where_idx == -1:
                    return {"rows": [], "rowcount": 0}
                table = sql[7:set_idx].strip()
                preview_sql = f"SELECT * FROM {table} {sql[where_idx:]}"
            else:
                return {"rows": [], "rowcount": None}
            result = execute_sql(plan["datasource_id"], preview_sql, limit=20)
            return {"rows": result.get("rows") or [],
                    "rowcount": result.get("rowcount")}
        except Exception as exc:
            logger.exception("db_row preview failed")
            return {"rows": [], "rowcount": None, "preview_error": str(exc)[:200]}

    def execute(self, approval):
        from agents.rag.sql import execute_sql
        payload = json.loads(approval.planned_query)
        sql = approval.user_edit or payload["sql"]
        result = execute_sql(payload["datasource_id"], sql, limit=10)
        result.setdefault("operation", payload.get("operation", "mutation"))
        return result


HANDLERS: Dict[str, MutationHandler] = {
    "document":     DocumentHandler(),
    "datasource":   DatasourceHandler(),
    "conversation": ConversationHandler(),
    "db_row":       DbRowHandler(),
}


# ==========================================================================
# Classifier — one LLM call to parse the mutation request
# ==========================================================================
_CLASSIFIER_PROMPT = """You decide how to handle a user's change request.

User message: "{message}"

Context the user has available:
- Uploaded documents: {n_documents}
- Connected datasources: {n_datasources}
- Prior conversations: {n_conversations}

Respond with ONE JSON object and nothing else:
{{
  "action": "delete" | "update" | "insert" | "archive" | "disable" | "enable" | "unknown",
  "target_type": "document" | "datasource" | "conversation" | "db_row" | "unknown",
  "target_hint": "<the title/name/id the user named, or empty if none>",
  "scope": "one" | "many" | "all" | "unknown",
  "value_changes": null,
  "clarity": "ready" | "needs_target" | "needs_scope" | "needs_value" | "unclear",
  "clarification_question": "<short question for the user if clarity is not 'ready'>"
}}

Rules:
- Pick the smallest, most specific target_type that fits.
  "delete a PDF"            → document
  "delete the chatbot db"   → datasource
  "clear old chats"         → conversation
  "delete trial users"      → db_row (needs their user table)
- target_hint is COPIED FROM THE USER, do NOT invent names.
- If the user didn't name a specific target, target_hint = "" and clarity = "needs_target".
- If the user said "all" / "every" / "clear everything" of a category,
  scope = "all" and clarity may be "ready" (we'll still ask for approval).
- If you can't tell what they want, clarity = "unclear" and provide a clarification_question.
- JSON ONLY. No prose, no code fences."""


def _classify(state: Dict[str, Any]) -> Dict[str, Any]:
    """Run the classifier LLM. Falls back to a conservative 'unclear' if
    the model is unavailable or returns garbage."""
    from documents.models import Document
    from datasources.models import DataSource
    from conversations.models import Conversation

    message = state.get("reformulated_message") or state.get("raw_message", "")
    user_id = state.get("user_id")

    counts = {
        "n_documents":     Document.objects.filter(user_id=user_id).count(),
        "n_datasources":   DataSource.objects.filter(is_active=True).count(),
        "n_conversations": Conversation.objects.filter(user_id=user_id).count(),
    }

    try:
        from agents.llm_factory import get_llm_for_role
        from llm_models.models import LLMRole
        _, llm = get_llm_for_role(LLMRole.ROUTING)
    except RuntimeError:
        return _unclear("No model available for mutation classification.")

    try:
        resp = llm.invoke(_CLASSIFIER_PROMPT.format(message=message, **counts))
        raw = resp.content if hasattr(resp, "content") else str(resp)
        parsed = _parse_json(raw)
    except Exception as exc:
        logger.exception("Mutation classifier failed")
        return _unclear(f"Classifier error: {exc.__class__.__name__}")

    # Validate and backfill defaults
    allowed_actions = {"delete","update","insert","archive","disable","enable","unknown"}
    allowed_targets = {"document","datasource","conversation","db_row","unknown"}
    allowed_clarity = {"ready","needs_target","needs_scope","needs_value","unclear"}

    parsed["action"] = parsed.get("action") if parsed.get("action") in allowed_actions else "unknown"
    parsed["target_type"] = parsed.get("target_type") if parsed.get("target_type") in allowed_targets else "unknown"
    parsed["target_hint"] = str(parsed.get("target_hint") or "")
    parsed["scope"] = parsed.get("scope") or "unknown"
    parsed["clarity"] = parsed.get("clarity") if parsed.get("clarity") in allowed_clarity else "unclear"
    parsed["clarification_question"] = parsed.get("clarification_question") or ""
    return parsed


def _unclear(reason: str) -> Dict[str, Any]:
    return {
        "action": "unknown", "target_type": "unknown", "target_hint": "",
        "scope": "unknown", "clarity": "unclear",
        "clarification_question": reason,
    }


# ==========================================================================
# The LangGraph node — orchestrator
# ==========================================================================
def mutation_planner(state: Dict[str, Any]) -> Dict[str, Any]:
    def _work(s):
        classification = _classify(s)
        emit_tool_call(s, "mutation_classify",
                       {"message": s.get("raw_message", "")[:120]},
                       classification)

        action = classification["action"]
        target_type = classification["target_type"]
        clarity = classification["clarity"]

        # ---- UNCLEAR / UNKNOWN: ask the user ----
        if target_type == "unknown" or action == "unknown" or clarity == "unclear":
            question = classification.get("clarification_question") \
                or "I'm not sure what you want me to change. Could you rephrase?"
            return {
                "needs_approval": False,
                "needs_clarification": True,
                "clarification_reason": question,
                "clarification_candidates": [],
            }

        handler: MutationHandler = HANDLERS.get(target_type)
        if handler is None:
            return {
                "needs_approval": False,
                "needs_clarification": True,
                "clarification_reason": f"I can't act on '{target_type}' yet.",
                "clarification_candidates": [],
            }

        # ---- NEEDS TARGET: show candidates ----
        if clarity == "needs_target" or (clarity == "ready"
                                         and target_type != "db_row"
                                         and not classification["target_hint"]):
            candidates = handler.list_candidates(s)
            return {
                "needs_approval": False,
                "needs_clarification": True,
                "clarification_reason":
                    f"Which {target_type} do you want to {action}? "
                    "Please reply with the name, number, or 'all'.",
                "clarification_candidates": candidates,
                "clarification_target_type": target_type,
                "clarification_action": action,
            }

        # ---- NEEDS VALUE: ask ----
        if clarity == "needs_value":
            return {
                "needs_approval": False,
                "needs_clarification": True,
                "clarification_reason": classification["clarification_question"]
                    or f"What value should I set when {action}-ing?",
                "clarification_candidates": [],
            }

        # ---- READY: resolve target + build approval ----
        resolved = handler.resolve_target(s, classification)
        if resolved is None:
            # Classifier said ready but we couldn't match anything.
            # Fall back to listing candidates.
            candidates = handler.list_candidates(s)
            return {
                "needs_approval": False,
                "needs_clarification": True,
                "clarification_reason":
                    f"I couldn't find a {target_type} matching "
                    f"\"{classification['target_hint']}\". "
                    f"Here's what you have — which one did you mean?",
                "clarification_candidates": candidates,
                "clarification_target_type": target_type,
                "clarification_action": action,
            }

        # Build the concrete payload stored on ApprovalRequest.planned_query
        if target_type == "db_row":
            plan = resolved["plan"]
            payload = {
                "datasource_id": plan["datasource_id"],
                "sql": plan["sql"],
                "operation": plan["operation"],
            }
            target_label = f"{plan.get('datasource_name', '?')}:" + \
                           ",".join(plan.get("tables_used", []))
        else:
            payload = {**resolved, "action": action}
            target_label = f"{target_type}:{resolved.get('name') or resolved.get('title') or resolved.get('id')}"

        preview = handler.preview(payload)

        approval = ApprovalRequest.objects.create(
            message_id=s["message_id"],
            action_type=f"{target_type}:{action}",
            target=target_label,
            planned_query=json.dumps(payload),
            affected_rows_preview=preview.get("rows") or [],
            estimated_affected_count=preview.get("rowcount"),
            status="pending",
        )

        s.setdefault("events", []).append({
            "type": "approval_required",
            "approval_id": str(approval.id),
            "action_type": approval.action_type,
            "target": approval.target,
            "planned_query": payload if target_type != "db_row" else payload["sql"],
            "affected_rows_preview": preview.get("rows") or [],
            "estimated_affected_count": preview.get("rowcount"),
        })

        return {
            "mutation_plan": {"target_type": target_type, "payload": payload},
            "approval_id": str(approval.id),
            "needs_approval": True,
            "estimated_rowcount": preview.get("rowcount"),
        }

    return run_node("mutation_planner", "Understanding the change", _work, state)


# ==========================================================================
# Executor — picks the right handler based on action_type
# ==========================================================================
def execute_mutation(state: Dict[str, Any]) -> Dict[str, Any]:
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

        # action_type is "target_type:action" — split it and dispatch.
        target_type, _, action = (approval.action_type or "").partition(":")
        handler = HANDLERS.get(target_type)
        if handler is None:
            result = {"success": False, "error": f"No handler for {target_type!r}",
                      "operation": action}
        else:
            try:
                result = handler.execute(approval)
            except Exception as exc:
                logger.exception("Handler execute failed")
                result = {"success": False, "error": str(exc)[:300], "operation": action}

        approval.status = "executed" if result.get("success") else "failed"
        approval.execution_result = result
        approval.resolved_at = timezone.now()
        approval.save(update_fields=["status", "execution_result", "resolved_at"])
        return {"mutation_result": result}

    return run_node("execute_mutation", "Executing the approved change", _work, state)


# ==========================================================================
# Helpers
# ==========================================================================
_ORDINALS = {
    "first": 1, "1st": 1, "one": 1,
    "second": 2, "2nd": 2, "two": 2,
    "third": 3, "3rd": 3, "three": 3,
    "fourth": 4, "4th": 4, "four": 4,
    "fifth": 5, "5th": 5, "five": 5,
    "last": -1,
}


def _parse_ordinal(hint: str) -> Optional[int]:
    """Turn 'the first one' / '2' / 'second' into an int, else None."""
    h = hint.lower().strip()
    for word, n in _ORDINALS.items():
        if word in h:
            return n
    m = re.search(r"\b(\d+)\b", h)
    if m:
        return int(m.group(1))
    return None


def _parse_json(text: str) -> Dict[str, Any]:
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1:
        return {}
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        # Try to recover from trailing commas, single quotes, etc.
        cleaned = re.sub(r",(\s*[}\]])", r"\1", text[start:end + 1])
        try:
            return json.loads(cleaned)
        except Exception:
            return {}
