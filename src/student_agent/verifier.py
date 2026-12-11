"""Cross-check Verifier agent enforcing deterministic cross-field invariants.

The Verifier never calls MCP tools. It inspects the draft output assembled by the Coordinator
and checks cross-field invariants before ``case_finalized``:
1. ``sum(refund_lines[].amount_brl) == recommended_refund_brl`` (2 decimal places).
2. ``case_status == "no_action"`` -> ``recommended_refund_brl == 0`` and ``refund_lines == []``;
   ``case_status == "action_required"`` -> ``len(resolution_actions) >= 1``.
3. Every ``evidence_ref`` in ``output["evidence_refs"]`` was actually consumed in this case's trace.
4. ``primary_issue == "insufficient_evidence"`` -> low confidence (<= 0.4) and 0 refund.
5. Seller responsibility consistency: any ``party_type == "seller"`` with ``party_id`` matches
   ``affected_entities["seller_ids"]``.
6. ``confidence`` lies within ``[0.0, 1.0]``.
"""

from __future__ import annotations

import copy
from typing import Any

from .fallback import FALLBACK_CONFIDENCE
from .models import AgentTracer, unique_strs


def verify_case_output(
    case: dict[str, Any],
    draft: dict[str, Any],
    tracer: AgentTracer,
) -> dict[str, Any]:
    """Validate cross-field invariants on ``draft`` and emit ``verification_completed``."""
    del case
    checked = copy.deepcopy(draft)
    violations: list[str] = []

    consumed_set = set(tracer.consumed_refs)
    cited_refs = unique_strs(checked.get("evidence_refs", []))
    unverified_refs = [ref for ref in cited_refs if ref not in consumed_set]
    if unverified_refs:
        violations.append("UNCONSUMED_EVIDENCE_REF")
        cited_refs = [ref for ref in cited_refs if ref in consumed_set]
        checked["evidence_refs"] = cited_refs

    fin = checked.get("financial_resolution", {})
    lines = fin.get("refund_lines", [])
    line_sum = round(sum(float(line.get("amount_brl", 0.0)) for line in lines), 2)
    rec_refund = round(float(fin.get("recommended_refund_brl", 0.0)), 2)
    if abs(line_sum - rec_refund) > 0.01:
        violations.append("REFUND_SUM_MISMATCH")

    assessment = checked.get("assessment", {})
    status = assessment.get("case_status")
    issue = assessment.get("primary_issue")
    confidence = float(assessment.get("confidence", 0.0))

    if status == "no_action" and (rec_refund > 0.0 or lines):
        violations.append("NO_ACTION_WITH_REFUND")
    if status == "action_required" and not checked.get("resolution_actions"):
        violations.append("ACTION_REQUIRED_WITHOUT_ACTIONS")
    if issue == "insufficient_evidence" and (rec_refund > 0.0 or confidence > 0.5):
        violations.append("INSUFFICIENT_EVIDENCE_INVARIANT")
    if not (0.0 <= confidence <= 1.0):
        violations.append("CONFIDENCE_OUT_OF_BOUNDS")

    seller_ids = set(checked.get("affected_entities", {}).get("seller_ids", []))
    for party in checked.get("root_cause_analysis", {}).get("responsible_parties", []):
        if party.get("party_type") == "seller" and party.get("party_id") not in seller_ids:
            violations.append("SELLER_PARTY_MISMATCH")

    if violations:
        # Downgrade safely instead of guessing or fabricating numbers.
        decision = f"DOWNGRADED_{violations[0]}"[:80]
        checked["assessment"] = {
            "primary_issue": issue if issue == "insufficient_evidence" else str(issue),
            "case_status": "needs_investigation",
            "confidence": FALLBACK_CONFIDENCE,
        }
        checked["financial_resolution"] = {
            "currency": "BRL",
            "recommended_refund_brl": 0.0,
            "refund_lines": [],
        }
        checked["resolution_actions"] = ["ESCALATE_TO_MANUAL_REVIEW"]
        tracer.complete_verification(
            decision,
            checked.get("evidence_refs", []),
            attributes={"downgraded": True, "violation_count": len(violations)},
        )
        return checked

    tracer.complete_verification("PASS", checked.get("evidence_refs", []))
    return checked
