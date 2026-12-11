"""Refund, Shipment, Data-Conflict, and Fulfillment-Policy specialist agents.

Scoped MCP tool permissions:
- ``refund-agent``:   ``get_refunds``
- ``shipment-agent``: ``get_shipment``
- ``policy-agent``:   ``get_policy`` (``refund_sla``, ``late_delivery``, ``data_sources``)

Resolves 5 ``primary_issue`` categories plus cross-source ``data_conflicts``:
1. ``refund_pending``          (existing refund record in ``pending`` status within SLA)
2. ``refund_failed``           (existing refund record in ``failed`` status -> re-issue)
3. ``late_delivery_seller``    (delivery date > estimated date; carrier handover > max limit)
4. ``late_delivery_logistics`` (delivery date > estimated date; carrier handover <= max limit)
5. ``unsupported_claim``       (evidence contradicts customer's late/non-receipt/payment claim)
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .agents_order_payment import (
    HIGH_CONFIDENCE,
    MISSING_EVIDENCE_CONFIDENCE,
    populate_order_items,
)
from .models import (
    AgentTracer,
    ComplaintCategory,
    OrderContext,
    SpecialistResolution,
    build_case_output,
)
from .resilience import ResilientGateway

MULTI_SELLER_LATE_CONFIDENCE = 0.90
TIMESTAMP_FMT = "%Y-%m-%d %H:%M:%S"


def _parse_timestamp(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    normalized = text.replace("T", " ").rstrip("Z")
    for fmt in (TIMESTAMP_FMT, "%Y-%m-%d"):
        try:
            return datetime.strptime(normalized[: len(fmt) if fmt == "%Y-%m-%d" else 19], fmt)
        except ValueError:
            continue
    return None


async def _fetch_policy(
    case_id: str,
    topic: str,
    decision_code: str,
    gateway: ResilientGateway,
    tracer: AgentTracer,
) -> str:
    """Delegate policy lookup to ``policy-agent`` and emit observable trace events."""
    tracer.assign("policy-agent", f"LOOKUP_POLICY_{topic.upper()}")
    policy_ev = await gateway.call("get_policy", case_id=case_id, topic=topic)
    policy_ref = tracer.consume("policy-agent", "get_policy", policy_ev)
    tracer.decide_policy("policy-agent", decision_code, policy_ev)
    tracer.handoff("policy-agent", f"POLICY_APPLIED_{topic.upper()}", evidence_refs=[policy_ref])
    return policy_ref


async def _try_refund_agent(
    case: dict[str, Any],
    order_ctx: OrderContext,
    gateway: ResilientGateway,
    tracer: AgentTracer,
) -> SpecialistResolution:
    """Inspect ``get_refunds`` for ``refund_failed`` or ``refund_pending``."""
    assert order_ctx.order_id is not None
    case_id = order_ctx.case_id
    order_id = order_ctx.order_id

    tracer.assign("refund-agent", "CHECK_REFUNDS")
    refunds_ev = await gateway.call("get_refunds", case_id=case_id, order_id=order_id)
    refunds = list(refunds_ev.get("data", {}).get("refunds") or [])
    if not refunds:
        tracer.handoff("refund-agent", "NO_REFUND_RECORDS")
        return SpecialistResolution(handled=False, decision_code="NO_REFUND_RECORDS")

    refunds_ref = tracer.consume("refund-agent", "get_refunds", refunds_ev)
    failed = [r for r in refunds if str(r.get("status") or "").lower() == "failed"]
    pending = [r for r in refunds if str(r.get("status") or "").lower() == "pending"]

    if failed:
        tracer.handoff("refund-agent", "REFUND_FAILED_DETECTED", evidence_refs=[refunds_ref])
        pol_ref = await _fetch_policy(
            case_id, "refund_sla", "REISSUE_FAILED_REFUND", gateway, tracer
        )
        refs = [r for r in (order_ctx.order_ref, refunds_ref, pol_ref) if r]
        pay_refs = [
            str(r["payment_reference"]) for r in failed if r.get("payment_reference")
        ]
        refund_lines = [
            {
                "reason_code": "FAILED_REFUND_REISSUE",
                "amount_brl": round(float(r.get("amount", 0.0)), 2),
                "entity_id": r.get("refund_id") or order_id,
            }
            for r in failed
        ]
        output = build_case_output(
            case_id=case_id,
            primary_issue="refund_failed",
            case_status="action_required",
            confidence=HIGH_CONFIDENCE,
            order_ids=[order_id],
            payment_references=pay_refs,
            ranked_causes=[{"cause_code": "REFUND_EXECUTION_FAILED", "rank": 1}],
            responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
            evidence_refs=refs,
            refund_lines=refund_lines,
            resolution_actions=["REISSUE_FAILED_REFUND"],
        )
        return SpecialistResolution(handled=True, output=output, decision_code="REFUND_FAILED")

    if pending:
        del case  # SLA rules from get_policy(topic="refund_sla") govern pending refunds
        tracer.handoff("refund-agent", "REFUND_PENDING_WITHIN_SLA", evidence_refs=[refunds_ref])
        pol_ref = await _fetch_policy(
            case_id, "refund_sla", "REFUND_PENDING_NO_NEW_REFUND", gateway, tracer
        )
        refs = [r for r in (order_ctx.order_ref, refunds_ref, pol_ref) if r]
        pay_refs = [
            str(r["payment_reference"]) for r in pending if r.get("payment_reference")
        ]
        output = build_case_output(
            case_id=case_id,
            primary_issue="refund_pending",
            case_status="no_action",
            confidence=HIGH_CONFIDENCE,
            order_ids=[order_id],
            payment_references=pay_refs,
            ranked_causes=[{"cause_code": "REFUND_PROCESSING_WITHIN_SLA", "rank": 1}],
            responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
            evidence_refs=refs,
            refund_lines=[],
            resolution_actions=[],
        )
        return SpecialistResolution(handled=True, output=output, decision_code="REFUND_PENDING")

    tracer.handoff("refund-agent", "REFUND_COMPLETED_ALREADY", evidence_refs=[refunds_ref])
    return SpecialistResolution(handled=False, decision_code="REFUND_COMPLETED_ALREADY")


async def _resolve_order_shipment_conflicts(
    order_ctx: OrderContext,
    shipment_data: dict[str, Any],
    gateway: ResilientGateway,
    tracer: AgentTracer,
) -> tuple[list[dict[str, Any]], str | None]:
    """Compare overlapping timestamps between ``order`` and ``shipment`` and apply policy."""
    field_pairs = (
        ("order_delivered_customer_date", "delivered_at", "delivered_at"),
        ("order_delivered_carrier_date", "handed_to_carrier_at", "handed_to_carrier_at"),
        ("order_estimated_delivery_date", "estimated_delivery_date", "estimated_delivery_date"),
    )
    mismatched_fields: list[str] = []
    for order_key, shipment_key, canonical_field in field_pairs:
        order_val = order_ctx.order_data.get(order_key)
        ship_val = shipment_data.get(shipment_key)
        if order_val and ship_val and str(order_val).strip() != str(ship_val).strip():
            mismatched_fields.append(canonical_field)

    if not mismatched_fields:
        return [], None

    data_sources_ref = await _fetch_policy(
        order_ctx.case_id,
        "data_sources",
        "AUTHORITATIVE_SOURCE_SHIPMENT",
        gateway,
        tracer,
    )
    conflicts = [
        {
            "field": field_name,
            "sources": ["order", "shipment"],
            "selected_source": "shipment",
            "resolution_code": "SHIPMENT_AUTHORITATIVE_PER_POLICY",
        }
        for field_name in mismatched_fields
    ]
    return conflicts, data_sources_ref


async def _run_shipment_agent(
    order_ctx: OrderContext,
    gateway: ResilientGateway,
    tracer: AgentTracer,
) -> SpecialistResolution:
    """Investigate delivery timeliness, carrier vs seller responsibility, and unsupported claims."""
    assert order_ctx.order_id is not None
    case_id = order_ctx.case_id
    order_id = order_ctx.order_id

    tracer.assign("shipment-agent", "CHECK_SHIPMENT")
    shipment_ev = await gateway.call("get_shipment", case_id=case_id, order_id=order_id)
    shipment_ref = tracer.consume("shipment-agent", "get_shipment", shipment_ev)
    shipment_data = dict(shipment_ev.get("data") or {})
    shipment_found = bool(shipment_data.get("found", True))

    if not shipment_found:
        tracer.handoff("shipment-agent", "SHIPMENT_NOT_FOUND", evidence_refs=[shipment_ref])
        refs = [r for r in (order_ctx.order_ref, shipment_ref) if r]
        output = build_case_output(
            case_id=case_id,
            primary_issue="insufficient_evidence",
            case_status="needs_investigation",
            confidence=MISSING_EVIDENCE_CONFIDENCE,
            order_ids=[order_id],
            ranked_causes=[{"cause_code": "SHIPMENT_RECORD_MISSING", "rank": 1}],
            responsible_parties=[{"party_type": "unknown", "party_id": None}],
            evidence_refs=refs,
            refund_lines=[],
            resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
        )
        return SpecialistResolution(
            handled=True, output=output, decision_code="SHIPMENT_NOT_FOUND"
        )

    shipment_ids = (
        [str(shipment_data["shipment_id"])] if shipment_data.get("shipment_id") else []
    )
    conflicts, conflict_policy_ref = await _resolve_order_shipment_conflicts(
        order_ctx, shipment_data, gateway, tracer
    )

    # Carrier tracking (shipment) is authoritative over the order record.
    delivered_ts = _parse_timestamp(
        shipment_data.get("delivered_at")
        or order_ctx.order_data.get("order_delivered_customer_date")
    )
    estimated_ts = _parse_timestamp(
        shipment_data.get("estimated_delivery_date")
        or order_ctx.order_data.get("order_estimated_delivery_date")
    )

    if delivered_ts is None or estimated_ts is None:
        tracer.handoff(
            "shipment-agent", "INCOMPLETE_DELIVERY_TIMESTAMPS", evidence_refs=[shipment_ref]
        )
        refs = [r for r in (order_ctx.order_ref, shipment_ref, conflict_policy_ref) if r]
        output = build_case_output(
            case_id=case_id,
            primary_issue="insufficient_evidence",
            case_status="needs_investigation",
            confidence=MISSING_EVIDENCE_CONFIDENCE,
            order_ids=[order_id],
            shipment_ids=shipment_ids,
            ranked_causes=[{"cause_code": "MISSING_DELIVERY_TIMESTAMP", "rank": 1}],
            responsible_parties=[{"party_type": "unknown", "party_id": None}],
            evidence_refs=refs,
            data_conflicts=conflicts,
            refund_lines=[],
            resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
        )
        return SpecialistResolution(
            handled=True, output=output, decision_code="MISSING_DELIVERY_TIMESTAMP"
        )

    # Delivery lateness to the customer is evaluated strictly by calendar date.
    is_late = delivered_ts.date() > estimated_ts.date()

    if not is_late:
        tracer.handoff(
            "shipment-agent", "DELIVERED_ON_TIME_UNSUPPORTED_CLAIM", evidence_refs=[shipment_ref]
        )
        late_pol_ref = await _fetch_policy(
            case_id, "late_delivery", "ON_TIME_DELIVERY_NO_COMPENSATION", gateway, tracer
        )
        refs = [
            r
            for r in (order_ctx.order_ref, shipment_ref, conflict_policy_ref, late_pol_ref)
            if r
        ]
        output = build_case_output(
            case_id=case_id,
            primary_issue="unsupported_claim",
            case_status="no_action",
            confidence=HIGH_CONFIDENCE,
            order_ids=[order_id],
            shipment_ids=shipment_ids,
            ranked_causes=[
                {"cause_code": "CLAIM_CONTRADICTED_BY_DELIVERY_EVIDENCE", "rank": 1}
            ],
            responsible_parties=[{"party_type": "customer", "party_id": None}],
            evidence_refs=refs,
            data_conflicts=conflicts,
            refund_lines=[],
            resolution_actions=[],
        )
        return SpecialistResolution(
            handled=True, output=output, decision_code="UNSUPPORTED_CLAIM"
        )

    # Order was delivered late: fetch order items for shipping_limit_date and freight_value.
    await populate_order_items(order_ctx, gateway, tracer, fetch_sellers=False)

    handed_ts = _parse_timestamp(
        shipment_data.get("handed_to_carrier_at")
        or order_ctx.order_data.get("order_delivered_carrier_date")
    )
    item_limits = [
        ts
        for ts in (_parse_timestamp(item.get("shipping_limit_date")) for item in order_ctx.items)
        if ts is not None
    ]
    latest_limit_ts = max(item_limits) if item_limits else _parse_timestamp(
        shipment_data.get("shipping_limit_date")
    )

    # Seller vs logistics attribution compares exact date AND time.
    seller_missed_cutoff = bool(
        handed_ts is not None and latest_limit_ts is not None and handed_ts > latest_limit_ts
    )
    freight_refund = order_ctx.freight_total_brl

    if seller_missed_cutoff:
        tracer.handoff("shipment-agent", "LATE_DELIVERY_SELLER", evidence_refs=[shipment_ref])
        late_pol_ref = await _fetch_policy(
            case_id, "late_delivery", "LATE_DELIVERY_SELLER_FREIGHT_REFUND", gateway, tracer
        )
        refs = [
            r
            for r in (
                order_ctx.order_ref,
                order_ctx.items_ref,
                shipment_ref,
                conflict_policy_ref,
                late_pol_ref,
            )
            if r
        ]
        parties = (
            [{"party_type": "seller", "party_id": sid} for sid in order_ctx.seller_ids]
            if order_ctx.seller_ids
            else [{"party_type": "unknown", "party_id": None}]
        )
        confidence = (
            MULTI_SELLER_LATE_CONFIDENCE if len(order_ctx.seller_ids) > 1 else HIGH_CONFIDENCE
        )
        output = build_case_output(
            case_id=case_id,
            primary_issue="late_delivery_seller",
            case_status="action_required",
            confidence=confidence,
            order_ids=[order_id],
            item_ids=order_ctx.item_ids,
            seller_ids=order_ctx.seller_ids,
            shipment_ids=shipment_ids,
            ranked_causes=[{"cause_code": "SELLER_LATE_CARRIER_HANDOVER", "rank": 1}],
            responsible_parties=parties,
            evidence_refs=refs,
            data_conflicts=conflicts,
            refund_lines=[
                {
                    "reason_code": "LATE_DELIVERY_FREIGHT_COMPENSATION",
                    "amount_brl": freight_refund,
                    "entity_id": order_id,
                }
            ],
            resolution_actions=["REFUND_SHIPPING_FREIGHT"],
        )
        return SpecialistResolution(
            handled=True, output=output, decision_code="LATE_DELIVERY_SELLER"
        )

    tracer.handoff("shipment-agent", "LATE_DELIVERY_LOGISTICS", evidence_refs=[shipment_ref])
    late_pol_ref = await _fetch_policy(
        case_id, "late_delivery", "LATE_DELIVERY_CARRIER_FREIGHT_REFUND", gateway, tracer
    )
    refs = [
        r
        for r in (
            order_ctx.order_ref,
            order_ctx.items_ref,
            shipment_ref,
            conflict_policy_ref,
            late_pol_ref,
        )
        if r
    ]
    carrier_id = shipment_data.get("carrier_id")
    output = build_case_output(
        case_id=case_id,
        primary_issue="late_delivery_logistics",
        case_status="action_required",
        confidence=HIGH_CONFIDENCE,
        order_ids=[order_id],
        item_ids=order_ctx.item_ids,
        seller_ids=order_ctx.seller_ids,
        shipment_ids=shipment_ids,
        ranked_causes=[{"cause_code": "CARRIER_TRANSIT_DELAY", "rank": 1}],
        responsible_parties=[
            {
                "party_type": "logistics_provider",
                "party_id": str(carrier_id) if carrier_id else None,
            }
        ],
        evidence_refs=refs,
        data_conflicts=conflicts,
        refund_lines=[
            {
                "reason_code": "LATE_DELIVERY_FREIGHT_COMPENSATION",
                "amount_brl": freight_refund,
                "entity_id": order_id,
            }
        ],
        resolution_actions=["REFUND_SHIPPING_FREIGHT"],
    )
    return SpecialistResolution(
        handled=True, output=output, decision_code="LATE_DELIVERY_LOGISTICS"
    )


async def run_fulfillment_and_refund_agents(
    case: dict[str, Any],
    order_ctx: OrderContext,
    intent: ComplaintCategory,
    gateway: ResilientGateway,
    tracer: AgentTracer,
) -> SpecialistResolution:
    """Dispatch Refund and Shipment specialist agents according to order status and complaint."""
    if (
        intent == ComplaintCategory.REFUND_STATUS
        or order_ctx.order_status in ("canceled", "unavailable")
    ):
        refund_res = await _try_refund_agent(case, order_ctx, gateway, tracer)
        if refund_res.handled:
            return refund_res

    return await _run_shipment_agent(order_ctx, gateway, tracer)
