"""Coordinator workflow for Day 24 L3A multi-agent e-commerce complaint investigation."""

from __future__ import annotations

from typing import Any

from .agents_fulfillment import run_fulfillment_and_refund_agents
from .agents_order_payment import (
    build_missing_order_output,
    run_order_agent,
    run_order_payment_specialists,
)
from .models import AgentTracer, classify_complaint
from .resilience import ResilientGateway
from .trace import TraceWriter
from .verifier import verify_case_output


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Coordinate specialist agents over MCP evidence and verify cross-field invariants.

    Architecture:
    1. Coordinator classifies the untrusted complaint into a coarse routing intent (via
       ``LLMGateway`` when configured, with mandatory deterministic rule fallback).
    2. ``order-agent`` fetches ``get_order``; missing orders resolve immediately to
       ``insufficient_evidence`` citing the ``found=false`` evidence reference.
    3. ``payment-agent`` + ``policy-agent`` (``agents_order_payment.py``) resolve canceled/paid,
       unavailable/paid, duplicate captures, overcharge mismatches, and valid split payments.
    4. Unhandled fulfillment/refund/delivery cases delegate to ``agents_fulfillment.py``
       (``shipment-agent``, ``refund-agent``, ``data_sources`` conflict resolver).
    5. ``verifier`` (``verifier.py``) checks refund totals, entity scope, trace-to-evidence
       linkage, seller responsibility, and confidence bounds before returning.
    """
    case_id = str(case["case_id"])
    tracer = AgentTracer(case_id=case_id, trace=trace)

    # 1. Coarse complaint routing (never treated as factual evidence).
    intent, _provider = await classify_complaint(case)

    # 2. Primary order lookup.
    order_ctx = await run_order_agent(case, gateway, tracer)

    # 3. Order/Payment domain specialists.
    resolution = await run_order_payment_specialists(case, order_ctx, intent, gateway, tracer)

    # 4. Fulfillment/Shipment/Refund domain specialists.
    if not resolution.handled or resolution.output is None:
        resolution = await run_fulfillment_and_refund_agents(
            case, order_ctx, intent, gateway, tracer
        )

    draft_output = resolution.output or build_missing_order_output(order_ctx)

    # 5. Cross-field verification (no MCP calls allowed in verifier).
    return verify_case_output(case, draft_output, tracer)
