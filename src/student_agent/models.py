"""Shared data structures, complaint classification, output builder, and trace helpers."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .llm_gateway import LLMGateway, build_llm_gateway_from_env, json_object_validator
from .trace import TraceWriter


class ComplaintCategory(StrEnum):
    """Coarse routing hint extracted from the untrusted customer complaint text."""

    REFUND_STATUS = "refund_status"
    CANCEL_OR_UNAVAILABLE = "cancel_or_unavailable"
    PAYMENT_ISSUE = "payment_issue"
    DELIVERY_OR_NONRECEIPT = "delivery_or_nonreceipt"
    UNKNOWN = "unknown"


_VALID_CATEGORIES = frozenset(item.value for item in ComplaintCategory)
_LLM_GATEWAY: LLMGateway | None = None


def get_shared_llm_gateway() -> LLMGateway:
    """Build the optional LLM gateway once per process; defaults to rules-only if unset."""
    global _LLM_GATEWAY
    if _LLM_GATEWAY is None:
        _LLM_GATEWAY = build_llm_gateway_from_env()
    return _LLM_GATEWAY


def classify_complaint_by_rules(message: str) -> ComplaintCategory:
    """Deterministic rule-based complaint classifier (also serves as mandatory LLM fallback)."""
    text = (message or "").lower()

    # Check explicit refund follow-up phrases before general cancellation keywords.
    if any(
        phrase in text
        for phrase in (
            "haven't received my refund",
            "havent received my refund",
            "where is the refund",
            "refund is still pending",
            "waiting for my refund",
        )
    ):
        return ComplaintCategory.REFUND_STATUS

    if any(
        phrase in text
        for phrase in (
            "unavailable",
            "out of stock",
            "was canceled",
            "got canceled",
            "cancelled",
        )
    ):
        return ComplaintCategory.CANCEL_OR_UNAVAILABLE

    if any(
        phrase in text
        for phrase in (
            "charged twice",
            "same charge twice",
            "double charge",
            "more than one charge",
            "several payments",
            "charged more than",
            "does not match what i bought",
            "amount taken",
            "wrong with the payment",
        )
    ):
        return ComplaintCategory.PAYMENT_ISSUE

    if any(
        phrase in text
        for phrase in (
            "late",
            "after the promised date",
            "never received",
            "never arrived",
            "shipping",
            "package",
            "delivered",
        )
    ):
        return ComplaintCategory.DELIVERY_OR_NONRECEIPT

    return ComplaintCategory.UNKNOWN


async def classify_complaint(case: dict[str, Any]) -> tuple[ComplaintCategory, str]:
    """Classify customer complaint intent via LLMGateway with mandatory deterministic fallback.

    Returns ``(category, provider_name)``. Never trusts the customer's numbers or claims as fact.
    """
    message = str(case.get("customer_message") or "")
    llm = get_shared_llm_gateway()
    if not llm.providers:
        return classify_complaint_by_rules(message), "rule_fallback"

    base_validator = json_object_validator("category")

    def _validate(raw: str) -> dict[str, Any]:
        parsed = base_validator(raw)
        if parsed.get("category") not in _VALID_CATEGORIES:
            raise ValueError(f"unsupported category: {parsed.get('category')!r}")
        return parsed

    result = await llm.complete(
        system=(
            "Classify the e-commerce complaint into one routing category. "
            "Reply with JSON: {\"category\": \"refund_status\" | \"cancel_or_unavailable\" | "
            "\"payment_issue\" | \"delivery_or_nonreceipt\" | \"unknown\"}."
        ),
        prompt=message,
        validate=_validate,
        fallback=lambda: {"category": classify_complaint_by_rules(message).value},
    )
    return ComplaintCategory(result.parsed["category"]), result.provider


class AgentTracer:
    """Per-case trace helper that keeps track of every consumed evidence reference."""

    def __init__(self, case_id: str, trace: TraceWriter) -> None:
        self.case_id = case_id
        self._trace = trace
        self.consumed_refs: list[str] = []
        self.ref_domains: dict[str, str] = {}

    def assign(
        self,
        target: str,
        decision_code: str,
        *,
        attributes: dict[str, str | int | float | bool | None] | None = None,
    ) -> None:
        self._trace.emit(
            case_id=self.case_id,
            event_type="task_assigned",
            actor="coordinator",
            target=target,
            decision_code=decision_code,
            attributes=attributes,
        )

    def consume(self, actor: str, tool_name: str, evidence: dict[str, Any]) -> str:
        ref = str(evidence["evidence_ref"])
        domain = str(evidence.get("domain") or "")
        if ref not in self.consumed_refs:
            self.consumed_refs.append(ref)
        if domain:
            self.ref_domains[ref] = domain
        self._trace.emit(
            case_id=self.case_id,
            event_type="tool_result_consumed",
            actor=actor,
            tool_name=tool_name,
            evidence_refs=[ref],
        )
        return ref

    def decide_policy(self, actor: str, decision_code: str, evidence: dict[str, Any]) -> str:
        ref = str(evidence["evidence_ref"])
        self._trace.emit(
            case_id=self.case_id,
            event_type="policy_decided",
            actor=actor,
            decision_code=decision_code,
            evidence_refs=[ref],
        )
        return ref

    def handoff(
        self,
        actor: str,
        decision_code: str,
        *,
        target: str = "coordinator",
        evidence_refs: list[str] | None = None,
    ) -> None:
        self._trace.emit(
            case_id=self.case_id,
            event_type="handoff",
            actor=actor,
            target=target,
            decision_code=decision_code,
            evidence_refs=unique_strs(evidence_refs) if evidence_refs else None,
        )

    def complete_verification(
        self,
        decision_code: str,
        evidence_refs: Iterable[str],
        *,
        attributes: dict[str, str | int | float | bool | None] | None = None,
    ) -> None:
        refs = unique_strs(evidence_refs)[:20]
        self._trace.emit(
            case_id=self.case_id,
            event_type="verification_completed",
            actor="verifier",
            decision_code=decision_code,
            evidence_refs=refs if refs else None,
            attributes=attributes,
        )


@dataclass
class OrderContext:
    """Structured result returned by the Order/Item specialist agent to the Coordinator."""

    case_id: str
    order_id: str | None
    found: bool
    order_data: dict[str, Any] = field(default_factory=dict)
    order_ref: str | None = None
    items: list[dict[str, Any]] = field(default_factory=list)
    items_ref: str | None = None
    seller_records: dict[str, dict[str, Any]] = field(default_factory=dict)
    seller_refs: list[str] = field(default_factory=list)

    @property
    def order_status(self) -> str:
        return str(self.order_data.get("order_status") or "")

    @property
    def item_ids(self) -> list[str]:
        return unique_strs(str(item["item_id"]) for item in self.items if item.get("item_id"))

    @property
    def seller_ids(self) -> list[str]:
        return unique_strs(str(item["seller_id"]) for item in self.items if item.get("seller_id"))

    @property
    def items_price_brl(self) -> float:
        return round(sum(float(item.get("price", 0.0)) for item in self.items), 2)

    @property
    def freight_total_brl(self) -> float:
        return round(sum(float(item.get("freight_value", 0.0)) for item in self.items), 2)

    @property
    def expected_order_total_brl(self) -> float:
        return round(
            sum(
                float(item.get("price", 0.0)) + float(item.get("freight_value", 0.0))
                for item in self.items
            ),
            2,
        )


@dataclass
class SpecialistResolution:
    """Result envelope handed back from a domain specialist pipeline to the Coordinator."""

    handled: bool
    output: dict[str, Any] | None = None
    decision_code: str = "UNHANDLED"


def unique_strs(values: Iterable[str] | None) -> list[str]:
    """Order-preserving deduplication of non-empty string identifiers."""
    if not values:
        return []
    return list(dict.fromkeys(v for v in values if isinstance(v, str) and v))


def build_case_output(
    *,
    case_id: str,
    primary_issue: str,
    case_status: str,
    confidence: float,
    order_ids: Iterable[str] = (),
    item_ids: Iterable[str] = (),
    seller_ids: Iterable[str] = (),
    payment_references: Iterable[str] = (),
    shipment_ids: Iterable[str] = (),
    ranked_causes: list[dict[str, Any]],
    responsible_parties: list[dict[str, Any]],
    evidence_refs: Iterable[str],
    data_conflicts: list[dict[str, Any]] | None = None,
    refund_lines: list[dict[str, Any]] | None = None,
    resolution_actions: Iterable[str] = (),
) -> dict[str, Any]:
    """Assemble a schema-compliant ``day24-l3a-output-v2`` dictionary."""
    normalized_lines = [
        {
            "reason_code": str(line["reason_code"])[:80],
            "amount_brl": round(max(0.0, float(line["amount_brl"])), 2),
            "entity_id": line.get("entity_id"),
        }
        for line in (refund_lines or [])
    ][:10]
    total_refund = round(sum(line["amount_brl"] for line in normalized_lines), 2)

    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": case_id,
        "assessment": {
            "primary_issue": primary_issue,
            "case_status": case_status,
            "confidence": round(min(1.0, max(0.0, float(confidence))), 4),
        },
        "affected_entities": {
            "order_ids": unique_strs(order_ids)[:20],
            "item_ids": unique_strs(item_ids)[:20],
            "seller_ids": unique_strs(seller_ids)[:20],
            "payment_references": unique_strs(payment_references)[:20],
            "shipment_ids": unique_strs(shipment_ids)[:20],
        },
        "root_cause_analysis": {
            "ranked_causes": ranked_causes[:5],
            "responsible_parties": responsible_parties[:5],
        },
        "evidence_refs": unique_strs(evidence_refs)[:30],
        "data_conflicts": list(data_conflicts or [])[:5],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": total_refund,
            "refund_lines": normalized_lines,
        },
        "resolution_actions": unique_strs(resolution_actions)[:8],
    }
