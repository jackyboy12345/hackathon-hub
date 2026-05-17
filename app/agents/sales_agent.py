"""
Sales agent — v2.8.

Parallel to the email agent. Where the email agent handles inbound procurement
emails (vendor → us), the sales agent handles inbound sales orders (customer
wants to buy from us).

Architecturally same shape:
  1. LLM parses unstructured input into structured fields (parser role only)
  2. Python looks up customer / materials in SAP (deterministic)
  3. Returns SalesEnrichment that the policy engine consumes
  4. Policy decides: pass-through, KYC-required block, monitoring flag

The LLM never decides whether KYC is required. That's the kyc.py module.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from decimal import Decimal
from typing import Any, Optional

from .. import audit, mock_sap, llm
from ..compliance import kyc


@dataclass
class SalesEnrichment:
    """Structured output from the sales agent for the policy engine."""
    requester_email: str = ""
    customer_id_hint: Optional[str] = None
    customer: Optional[dict] = None        # full customer record if matched
    customer_match_confidence: str = "none"  # exact | fuzzy | none
    items: list[dict] = field(default_factory=list)
    total_value_aud: float = 0.0
    kyc_assessment: Optional[dict] = None   # from kyc.assess_kyc_requirement
    sap_unavailable: bool = False
    parsing_notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


SALES_PARSER_SYSTEM = """You are a sales-order parser. You receive an inbound email from a customer
who wants to buy from us. Extract the structured request.

Return strict JSON:
{
  "requester_email": "<sender email>",
  "company_name": "<company name if mentioned, else null>",
  "customer_id_hint": "<customer ID like C00001 if explicitly stated, else null>",
  "items": [
    {"description": "<material described>", "quantity": <int>, "unit_price_hint": <number or null>}
  ],
  "estimated_total_aud": <number or null>,
  "notes": ["<any short observation that would help a reviewer>"]
}

Rules:
- Be conservative — if the email doesn't say something explicitly, leave it null.
- For "estimated_total_aud", multiply quantity × unit_price if both are given; otherwise null.
- Don't infer customer IDs from company names. The Python side will resolve company → customer.
- Items list can be empty if the email is an enquiry, not an order."""


def enrich(email_body: str, correlation_id: str, case_id: str) -> SalesEnrichment:
    """End-to-end enrichment: parse → resolve customer → compute totals → KYC assess."""
    audit.log_event(correlation_id, "sales_agent", "enrichment_started",
                    {"email_preview": email_body[:160]}, case_id=case_id)

    # 1. LLM parses (parser role only — no decisions)
    try:
        parsed = llm.call_json(prompt=email_body, system_instruction=SALES_PARSER_SYSTEM)
    except Exception as e:
        audit.log_event(correlation_id, "sales_agent", "parser_failed",
                        {"error": str(e)[:200]}, case_id=case_id)
        parsed = {}

    enrichment = SalesEnrichment(
        requester_email=parsed.get("requester_email", "") or "",
        customer_id_hint=parsed.get("customer_id_hint"),
        items=parsed.get("items", []) or [],
        parsing_notes=parsed.get("notes", []) or [],
    )

    # 2. Resolve customer (Python, deterministic)
    customer = None
    company_name = parsed.get("company_name") or ""
    if enrichment.customer_id_hint:
        customer = mock_sap.lookup_customer(enrichment.customer_id_hint)
        if customer:
            enrichment.customer_match_confidence = "exact"
    if not customer and company_name:
        customer = mock_sap.lookup_customer(company_name)
        if customer:
            enrichment.customer_match_confidence = "fuzzy"
    enrichment.customer = customer

    # If SAP returned nothing AND mock_sap signalled unreachable, propagate flag
    if customer is None:
        # Check if SAP service is reachable at all
        health = mock_sap.health()
        if health is None or not health.get("ok"):
            enrichment.sap_unavailable = True

    # 3. Compute total value (Python, deterministic)
    total = Decimal("0")
    for item in enrichment.items:
        qty = Decimal(str(item.get("quantity", 0) or 0))
        unit = Decimal(str(item.get("unit_price_hint", 0) or 0))
        total += qty * unit
    # If parser provided a higher-confidence total, use it
    if parsed.get("estimated_total_aud"):
        try:
            parser_total = Decimal(str(parsed["estimated_total_aud"]))
            if parser_total > total:
                total = parser_total
        except Exception:
            pass
    enrichment.total_value_aud = float(total)

    # 4. KYC assessment (pure Python, no LLM)
    if customer:
        enrichment.kyc_assessment = kyc.assess_kyc_requirement(customer, float(total))
    else:
        # Unknown customer — treat as new business customer needing full CDD
        # if there's a company name in the request (otherwise it's an enquiry)
        if company_name and (enrichment.items or total > 0):
            synthetic_customer = {
                "customer_id": "(new)",
                "name": company_name,
                "customer_type": "business",
                "kyc_status": "none",
                "ubo_verified": False,
                "sanctions_status": "pending",
                "pep_status": "pending",
            }
            enrichment.kyc_assessment = kyc.assess_kyc_requirement(synthetic_customer, float(total))
            enrichment.kyc_assessment["reason"] = (
                f"New customer '{company_name}' not in master data. " + enrichment.kyc_assessment["reason"]
            )

    audit.log_event(correlation_id, "sales_agent", "enrichment_complete", {
        "customer_match": enrichment.customer_match_confidence,
        "customer_id": (customer or {}).get("customer_id"),
        "items_count": len(enrichment.items),
        "total_aud": enrichment.total_value_aud,
        "kyc_required": (enrichment.kyc_assessment or {}).get("required", False),
        "kyc_blocks": (enrichment.kyc_assessment or {}).get("blocks_sale", False),
        "kyc_tier": (enrichment.kyc_assessment or {}).get("tier"),
    }, case_id=case_id)

    return enrichment
