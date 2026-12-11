"""Order/Item, Payment, and Order/Payment-Policy specialist agents.

Scoped MCP tool permissions:
- ``order-agent``:   ``get_order``, ``get_order_items``, ``get_seller`` (only when items exist)
- ``payment-agent``: ``get_payments``
- ``policy-agent``:  ``get_policy`` with ``topic`` in ``{"refund", "payments"}``

Resolves 6 ``primary_issue`` categories:
1. ``insufficient_evidence``  (order missing or no referenced order ID)
2. ``canceled_order_paid``    (canceled order with captured payment and no existing refund record)
3. ``unavailable_order_paid`` (unavailable order with captured payment and no existing refund)
4. ``duplicate_charge``       (>=2 captures sharing the same ``authorization_id`` and amount)
5. ``payment_mismatch``       (captured sum exceeds ``items price + freight``)
6. ``valid_split_payment``    (>=2 distinct captures whose sum equals ``items price + freight``)
"""

from __future__ import annotations

from typing import Any

from .models import (
    AgentTracer,
    ComplaintCategory,
    OrderContext,
    SpecialistResolution,
    build_case_output,
)
from .resilience import ResilientGateway

HIGH_CONFIDENCE = 0.95
MISSING_EVIDENCE_CONFIDENCE = 0.25
MONEY_TOLERANCE = 0.01


def _captured_payments(payments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filter and deterministically order captured payment records."""
    captured = [
        p for p in payments if str(p.get("status") or "captured").lower() == "captured"
    ]
    return sorted(
        captured,
        key=lambda p: (int(p.get("payment_sequential", 0)), str(p.get("captured_at") or "")),
    )


def _find_duplicate_captures(captured: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Identify captures repeating an earlier ``(authorization_id, payment_value)`` pair."""
    seen: set[tuple[str, float]] = set()
    duplicates: list[dict[str, Any]] = []
    for payment in captured:
        auth_id = str(payment.get("authorization_id") or "").strip()
        amount = round(float(payment.get("payment_value", 0.0)), 2)
        if not auth_id:
            continue
        signature = (auth_id, amount)
        if signature in seen:
            duplicates.append(payment)
        else:
            seen.add(signature)
    return duplicates


async def run_order_agent(
    case: dict[str, Any],
    gateway: ResilientGateway,
    tracer: AgentTracer,
) -> OrderContext:
    """Look up the primary referenced order via MCP ``get_order``."""
    case_id = str(case["case_id"])
    referenced = case.get("referenced_order_ids") or []
    order_id = str(referenced[0]).strip() if referenced else None

    tracer.assign("order-agent", "LOOKUP_ORDER")
    if not order_id:
        tracer.handoff("order-agent", "MISSING_ORDER_REFERENCE")
        return OrderContext(case_id=case_id, order_id=None, found=False)

    order_ev = await gateway.call("get_order", case_id=case_id, order_id=order_id)
    order_ref = tracer.consume("order-agent", "get_order", order_ev)
    order_data = dict(order_ev.get("data") or {})
    found = bool(order_data.get("found", True))

    if not found:
        tracer.handoff("order-agent", "ORDER_NOT_FOUND", evidence_refs=[order_ref])
        return OrderContext(
            case_id=case_id,
            order_id=order_id,
            found=False,
            order_data=order_data,
            order_ref=order_ref,
        )

    tracer.handoff("order-agent", "ORDER_FOUND", evidence_refs=[order_ref])
    return OrderContext(
        case_id=case_id,
        order_id=order_id,
        found=True,
        order_data=order_data,
        order_ref=order_ref,
    )


async def populate_order_items(
    order_ctx: OrderContext,
    gateway: ResilientGateway,
    tracer: AgentTracer,
    *,
    fetch_sellers: bool = False,
) -> None:
    """Load ``get_order_items`` (and optionally ``get_seller`` when items exist) idempotently."""
    if not order_ctx.found or not order_ctx.order_id:
        return

    handoff_refs: list[str] = []
    need_items = order_ctx.items_ref is None
    need_sellers = fetch_sellers and not order_ctx.seller_refs

    if not need_items and not need_sellers:
        return

    tracer.assign("order-agent", "LOOKUP_ORDER_ITEMS")
    if need_items:
        items_ev = await gateway.call(
            "get_order_items",
            case_id=order_ctx.case_id,
            order_id=order_ctx.order_id,
        )
        items_ref = tracer.consume("order-agent", "get_order_items", items_ev)
        order_ctx.items = list(items_ev.get("data", {}).get("items") or [])
        order_ctx.items_ref = items_ref
        handoff_refs.append(items_ref)

    # Never guess a seller_id when items == [] (e.g. unavailable orders).
    if fetch_sellers and order_ctx.seller_ids and not order_ctx.seller_refs:
        for seller_id in order_ctx.seller_ids:
            seller_ev = await gateway.call(
                "get_seller",
                case_id=order_ctx.case_id,
                seller_id=seller_id,
            )
            s_ref = tracer.consume("order-agent", "get_seller", seller_ev)
            order_ctx.seller_records[seller_id] = dict(seller_ev.get("data") or {})
            order_ctx.seller_refs.append(s_ref)
            handoff_refs.append(s_ref)

    tracer.handoff("order-agent", "ORDER_ITEMS_LOADED", evidence_refs=handoff_refs)


def build_missing_order_output(order_ctx: OrderContext) -> dict[str, Any]:
    """Construct ``insufficient_evidence`` output citing the ``found=false`` evidence ref."""
    cause = "ORDER_NOT_FOUND" if order_ctx.order_id else "MISSING_ORDER_ID"
    refs = [order_ctx.order_ref] if order_ctx.order_ref else []
    return build_case_output(
        case_id=order_ctx.case_id,
        primary_issue="insufficient_evidence",
        case_status="needs_investigation",
        confidence=MISSING_EVIDENCE_CONFIDENCE,
        ranked_causes=[{"cause_code": cause, "rank": 1}],
        responsible_parties=[{"party_type": "unknown", "party_id": None}],
        evidence_refs=refs,
        refund_lines=[],
        resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
    )


async def _fetch_policy(
    case_id: str,
    topic: str,
    decision_code: str,
    gateway: ResilientGateway,
    tracer: AgentTracer,
) -> str:
    """Delegate business rule lookup to ``policy-agent`` and record trace events."""
    tracer.assign("policy-agent", f"LOOKUP_POLICY_{topic.upper()}")
    policy_ev = await gateway.call("get_policy", case_id=case_id, topic=topic)
    policy_ref = tracer.consume("policy-agent", "get_policy", policy_ev)
    tracer.decide_policy("policy-agent", decision_code, policy_ev)
    tracer.handoff("policy-agent", f"POLICY_APPLIED_{topic.upper()}", evidence_refs=[policy_ref])
    return policy_ref


async def _has_existing_refund_records(
    case_id: str,
    order_id: str,
    gateway: ResilientGateway,
) -> bool:
    """Probe ``get_refunds`` via idempotent cache so refund-SLA cases route to ``refund-agent``.

    Does not emit ``tool_result_consumed`` here: if refunds exist, ``refund-agent`` consumes
    the cached result with zero extra server calls; if empty, ``canceled_order_paid`` does
    not cite an unused ``refund`` domain ref.
    """
    refunds_ev = await gateway.call("get_refunds", case_id=case_id, order_id=order_id)
    refunds = refunds_ev.get("data", {}).get("refunds") or []
    return len(refunds) > 0


async def _handle_canceled_order(
    order_ctx: OrderContext,
    intent: ComplaintCategory,
    gateway: ResilientGateway,
    tracer: AgentTracer,
) -> SpecialistResolution:
    """Resolve ``canceled_order_paid``, or defer to ``refund-agent`` if a refund exists."""
    assert order_ctx.order_id is not None
    case_id = order_ctx.case_id
    order_id = order_ctx.order_id

    if intent == ComplaintCategory.REFUND_STATUS or await _has_existing_refund_records(
        case_id, order_id, gateway
    ):
        return SpecialistResolution(handled=False, decision_code="DELEGATE_EXISTING_REFUND")

    tracer.assign("payment-agent", "CHECK_CANCELED_ORDER_PAYMENTS")
    pay_ev = await gateway.call("get_payments", case_id=case_id, order_id=order_id)
    pay_ref = tracer.consume("payment-agent", "get_payments", pay_ev)
    captured = _captured_payments(pay_ev.get("data", {}).get("payments") or [])
    captured_total = round(sum(float(p.get("payment_value", 0.0)) for p in captured), 2)

    if captured_total <= 0.0:
        tracer.handoff("payment-agent", "NO_CAPTURED_PAYMENT_ON_CANCELED", evidence_refs=[pay_ref])
        return SpecialistResolution(handled=False, decision_code="NO_CAPTURED_PAYMENT")

    tracer.handoff("payment-agent", "CANCELED_ORDER_PAID_CONFIRMED", evidence_refs=[pay_ref])
    pol_ref = await _fetch_policy(
        case_id, "refund", "FULL_REFUND_CANCELED_ORDER", gateway, tracer
    )

    refs = [r for r in (order_ctx.order_ref, pay_ref, pol_ref) if r]
    pay_refs = [str(p["payment_reference"]) for p in captured if p.get("payment_reference")]
    output = build_case_output(
        case_id=case_id,
        primary_issue="canceled_order_paid",
        case_status="action_required",
        confidence=HIGH_CONFIDENCE,
        order_ids=[order_id],
        payment_references=pay_refs,
        ranked_causes=[{"cause_code": "CANCELED_ORDER_CHARGED", "rank": 1}],
        responsible_parties=[{"party_type": "platform", "party_id": None}],
        evidence_refs=refs,
        refund_lines=[
            {
                "reason_code": "CANCELED_ORDER_PAID",
                "amount_brl": captured_total,
                "entity_id": order_id,
            }
        ],
        resolution_actions=["ISSUE_FULL_REFUND"],
    )
    return SpecialistResolution(handled=True, output=output, decision_code="CANCELED_ORDER_PAID")


async def _handle_unavailable_order(
    order_ctx: OrderContext,
    intent: ComplaintCategory,
    gateway: ResilientGateway,
    tracer: AgentTracer,
) -> SpecialistResolution:
    """Resolve ``unavailable_order_paid`` (safely handling ``items == []``)."""
    assert order_ctx.order_id is not None
    case_id = order_ctx.case_id
    order_id = order_ctx.order_id

    if intent == ComplaintCategory.REFUND_STATUS or await _has_existing_refund_records(
        case_id, order_id, gateway
    ):
        return SpecialistResolution(handled=False, decision_code="DELEGATE_EXISTING_REFUND")

    await populate_order_items(order_ctx, gateway, tracer, fetch_sellers=True)

    tracer.assign("payment-agent", "CHECK_UNAVAILABLE_ORDER_PAYMENTS")
    pay_ev = await gateway.call("get_payments", case_id=case_id, order_id=order_id)
    pay_ref = tracer.consume("payment-agent", "get_payments", pay_ev)
    captured = _captured_payments(pay_ev.get("data", {}).get("payments") or [])
    captured_total = round(sum(float(p.get("payment_value", 0.0)) for p in captured), 2)

    if captured_total <= 0.0:
        tracer.handoff(
            "payment-agent", "NO_CAPTURED_PAYMENT_ON_UNAVAILABLE", evidence_refs=[pay_ref]
        )
        return SpecialistResolution(handled=False, decision_code="NO_CAPTURED_PAYMENT")

    tracer.handoff("payment-agent", "UNAVAILABLE_ORDER_PAID_CONFIRMED", evidence_refs=[pay_ref])
    pol_ref = await _fetch_policy(
        case_id, "refund", "FULL_REFUND_UNAVAILABLE_ORDER", gateway, tracer
    )

    if order_ctx.seller_ids:
        parties = [
            {"party_type": "seller", "party_id": order_ctx.seller_ids[0]},
            {"party_type": "platform", "party_id": None},
        ]
    else:
        parties = [{"party_type": "platform", "party_id": None}]

    refs = [
        r
        for r in (
            order_ctx.order_ref,
            order_ctx.items_ref,
            *order_ctx.seller_refs,
            pay_ref,
            pol_ref,
        )
        if r
    ]
    pay_refs = [str(p["payment_reference"]) for p in captured if p.get("payment_reference")]
    output = build_case_output(
        case_id=case_id,
        primary_issue="unavailable_order_paid",
        case_status="action_required",
        confidence=HIGH_CONFIDENCE,
        order_ids=[order_id],
        item_ids=order_ctx.item_ids,
        seller_ids=order_ctx.seller_ids,
        payment_references=pay_refs,
        ranked_causes=[{"cause_code": "ITEM_UNAVAILABLE_AFTER_PAYMENT", "rank": 1}],
        responsible_parties=parties,
        evidence_refs=refs,
        refund_lines=[
            {
                "reason_code": "UNAVAILABLE_ORDER_PAID",
                "amount_brl": captured_total,
                "entity_id": order_id,
            }
        ],
        resolution_actions=["ISSUE_FULL_REFUND"],
    )
    return SpecialistResolution(
        handled=True, output=output, decision_code="UNAVAILABLE_ORDER_PAID"
    )


async def _handle_payment_investigation(
    order_ctx: OrderContext,
    gateway: ResilientGateway,
    tracer: AgentTracer,
) -> SpecialistResolution:
    """Investigate ``duplicate_charge``, ``payment_mismatch``, and ``valid_split_payment``."""
    assert order_ctx.order_id is not None
    case_id = order_ctx.case_id
    order_id = order_ctx.order_id

    await populate_order_items(order_ctx, gateway, tracer, fetch_sellers=False)

    tracer.assign("payment-agent", "CHECK_PAYMENTS")
    pay_ev = await gateway.call("get_payments", case_id=case_id, order_id=order_id)
    pay_ref = tracer.consume("payment-agent", "get_payments", pay_ev)
    captured = _captured_payments(pay_ev.get("data", {}).get("payments") or [])
    captured_total = round(sum(float(p.get("payment_value", 0.0)) for p in captured), 2)
    expected_total = order_ctx.expected_order_total_brl
    pay_refs = [str(p["payment_reference"]) for p in captured if p.get("payment_reference")]

    # 1. Duplicate capture: same authorization_id and same payment_value.
    duplicates = _find_duplicate_captures(captured)
    if duplicates:
        tracer.handoff("payment-agent", "DUPLICATE_CAPTURE_DETECTED", evidence_refs=[pay_ref])
        pol_ref = await _fetch_policy(
            case_id, "payments", "REFUND_DUPLICATE_CAPTURE", gateway, tracer
        )
        refs = [r for r in (order_ctx.order_ref, order_ctx.items_ref, pay_ref, pol_ref) if r]
        refund_lines = [
            {
                "reason_code": "DUPLICATE_CAPTURE",
                "amount_brl": round(float(dup.get("payment_value", 0.0)), 2),
                "entity_id": dup.get("payment_reference"),
            }
            for dup in duplicates
        ]
        output = build_case_output(
            case_id=case_id,
            primary_issue="duplicate_charge",
            case_status="action_required",
            confidence=HIGH_CONFIDENCE,
            order_ids=[order_id],
            item_ids=order_ctx.item_ids,
            seller_ids=order_ctx.seller_ids,
            payment_references=pay_refs,
            ranked_causes=[{"cause_code": "DUPLICATE_PAYMENT_CAPTURE", "rank": 1}],
            responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
            evidence_refs=refs,
            refund_lines=refund_lines,
            resolution_actions=["REFUND_DUPLICATE_CAPTURE"],
        )
        return SpecialistResolution(handled=True, output=output, decision_code="DUPLICATE_CHARGE")

    # 2. Overcharge / payment mismatch: captured total exceeds items price + freight.
    overcharge = round(captured_total - expected_total, 2)
    if order_ctx.items and overcharge > MONEY_TOLERANCE:
        tracer.handoff("payment-agent", "PAYMENT_OVERCHARGE_DETECTED", evidence_refs=[pay_ref])
        pol_ref = await _fetch_policy(
            case_id, "payments", "REFUND_OVERCHARGE_DIFFERENCE", gateway, tracer
        )
        refs = [r for r in (order_ctx.order_ref, order_ctx.items_ref, pay_ref, pol_ref) if r]
        primary_capture = max(
            captured,
            key=lambda p: float(p.get("payment_value", 0.0)),
            default={},
        )
        target_entity = primary_capture.get("payment_reference") or order_id
        output = build_case_output(
            case_id=case_id,
            primary_issue="payment_mismatch",
            case_status="action_required",
            confidence=HIGH_CONFIDENCE,
            order_ids=[order_id],
            item_ids=order_ctx.item_ids,
            seller_ids=order_ctx.seller_ids,
            payment_references=pay_refs,
            ranked_causes=[{"cause_code": "CAPTURED_AMOUNT_EXCEEDS_ORDER_TOTAL", "rank": 1}],
            responsible_parties=[{"party_type": "platform", "party_id": None}],
            evidence_refs=refs,
            refund_lines=[
                {
                    "reason_code": "PAYMENT_OVERCHARGE",
                    "amount_brl": overcharge,
                    "entity_id": target_entity,
                }
            ],
            resolution_actions=["REFUND_OVERCHARGE_DIFFERENCE"],
        )
        return SpecialistResolution(handled=True, output=output, decision_code="PAYMENT_MISMATCH")

    # 3. Valid split payment: multiple captures whose sum matches items price + freight.
    if len(captured) > 1 and abs(overcharge) <= MONEY_TOLERANCE:
        tracer.handoff("payment-agent", "VALID_SPLIT_PAYMENT_CONFIRMED", evidence_refs=[pay_ref])
        pol_ref = await _fetch_policy(
            case_id, "payments", "VALID_SPLIT_PAYMENT_NO_REFUND", gateway, tracer
        )
        refs = [r for r in (order_ctx.order_ref, order_ctx.items_ref, pay_ref, pol_ref) if r]
        output = build_case_output(
            case_id=case_id,
            primary_issue="valid_split_payment",
            case_status="no_action",
            confidence=HIGH_CONFIDENCE,
            order_ids=[order_id],
            item_ids=order_ctx.item_ids,
            seller_ids=order_ctx.seller_ids,
            payment_references=pay_refs,
            ranked_causes=[{"cause_code": "VALID_SPLIT_PAYMENT_CAPTURES", "rank": 1}],
            responsible_parties=[{"party_type": "customer", "party_id": None}],
            evidence_refs=refs,
            refund_lines=[],
            resolution_actions=[],
        )
        return SpecialistResolution(
            handled=True, output=output, decision_code="VALID_SPLIT_PAYMENT"
        )

    tracer.handoff("payment-agent", "PAYMENTS_NORMAL_DELEGATE", evidence_refs=[pay_ref])
    return SpecialistResolution(handled=False, decision_code="PAYMENTS_NORMAL")


async def run_order_payment_specialists(
    case: dict[str, Any],
    order_ctx: OrderContext,
    intent: ComplaintCategory,
    gateway: ResilientGateway,
    tracer: AgentTracer,
) -> SpecialistResolution:
    """Dispatch Order/Payment domain specialists according to order state & intent."""
    del case
    if not order_ctx.found:
        return SpecialistResolution(
            handled=True,
            output=build_missing_order_output(order_ctx),
            decision_code="INSUFFICIENT_EVIDENCE_NOT_FOUND",
        )

    status = order_ctx.order_status
    if status == "canceled":
        return await _handle_canceled_order(order_ctx, intent, gateway, tracer)

    if status == "unavailable":
        return await _handle_unavailable_order(order_ctx, intent, gateway, tracer)

    if intent in (
        ComplaintCategory.PAYMENT_ISSUE,
        ComplaintCategory.CANCEL_OR_UNAVAILABLE,
        ComplaintCategory.UNKNOWN,
    ):
        return await _handle_payment_investigation(order_ctx, gateway, tracer)

    return SpecialistResolution(handled=False, decision_code="DELEGATE_FULFILLMENT_OR_REFUND")
