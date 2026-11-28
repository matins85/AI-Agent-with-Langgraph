"""Input-side guardrails: PII detection + prompt injection heuristics."""
from __future__ import annotations
import re
from typing import Dict, Any

from ._emit import run_node

INJECTION_PATTERNS = [
    r"ignore (previous|above|all) instructions",
    r"disregard (the )?(system|prior|above)",
    r"you are now ",
    r"forget everything",
    r"</?system>",
    r"<\|.*?\|>",
    r"\bprompt injection\b",
]

PII_PATTERNS = {
    "email": re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    "credit_card": re.compile(r"\b(?:\d[ -]*?){13,16}\b"),
    "ssn": re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
}


def input_guardrails(state: Dict[str, Any]) -> Dict[str, Any]:
    def _work(s):
        msg = s.get("raw_message", "")
        flags = []
        if any(re.search(p, msg, re.IGNORECASE) for p in INJECTION_PATTERNS):
            flags.append("possible_prompt_injection")
        detected_pii = [name for name, pat in PII_PATTERNS.items() if pat.search(msg)]
        if detected_pii:
            flags.append(f"pii:{','.join(detected_pii)}")
        return {"input_flags": flags}

    return run_node("input_guardrails",
                    "Checking for PII and prompt injection",
                    _work, state)
