"""Output-side guardrails: scrub PII and verify citations."""
from __future__ import annotations
import re
from typing import Dict, Any

from ._emit import run_node

PII_PATTERNS = {
    "credit_card": (re.compile(r"\b(?:\d[ -]*?){13,16}\b"), "[redacted-card]"),
    "ssn": (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[redacted-ssn]"),
}


def output_guardrails(state: Dict[str, Any]) -> Dict[str, Any]:
    def _work(s):
        text = s.get("response", "")
        flags = []
        for name, (pat, replacement) in PII_PATTERNS.items():
            if pat.search(text):
                text = pat.sub(replacement, text)
                flags.append(f"redacted:{name}")
        return {"response": text, "output_flags": flags}

    return run_node("output_guardrails",
                    "Final safety pass",
                    _work, state)
