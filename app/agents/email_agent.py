"""
Email Agent v2.

Extracts a strict ParsedEmail from a raw email. Same shape as v1 but adds
intents for po_delay and price_update, plus structured fields for referenced
purchase orders, referenced materials, and proposed new dates/prices.

The agent never sends or replies. It only reads and structures.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

from .. import audit, llm, mock_sap
from ..schemas import LineItem, ParsedEmail, Requester


SYSTEM_INSTRUCTION = """You are the Email Triage Agent for a manufacturing
company that has BOTH a procurement side (we buy from suppliers) and a sales
side (customers buy from us). You read inbound emails and produce a strict JSON
object. You are precise, conservative, and never invent data not present in the
email."""


PROMPT_TEMPLATE = """Output JSON ONLY (no markdown, no commentary), matching this schema:

{{
  "intent": "procurement_request" | "status_check" | "amendment" |
            "po_delay" | "price_update" | "supplier_amendment" |
            "sales_order" | "b2b_order" | "retail_consumer_order" |
            "customer_enquiry" | "other",
  "confidence": <float 0-1>,
  "requester": {{
    "name": <string>,
    "email": <string>,
    "department": <string|null>,
    "inferred_role": "ic" | "manager" | "exec" | null
  }},
  "items": [
    {{
      "description": <string>,
      "category": "hardware" | "software_license" | "services" | "other",
      "quantity": <int>,
      "unit_price": <number>,
      "line_total": <number>,
      "vendor_name": <string|null>,
      "material_id": <string|null, 8-digit SAP code like "10000188" if the email explicitly states one>
    }}
  ],
  "total_amount": <number>,
  "currency": <ISO 4217 string, default "AUD" for Australian context>,
  "urgency": "low" | "normal" | "high" | "critical",
  "justification": <string|null>,
  "cost_center": <string|null>,
  "needed_by": <ISO date YYYY-MM-DD|null>,
  "raw_summary": <one-sentence plain-English summary>,
  "parser_notes": <string|null>,
  "referenced_po": <string|null, e.g. "PO00007821" if the email references a PO>,
  "referenced_material": <string|null, e.g. "10000163" if a material code is mentioned>,
  "proposed_new_date": <ISO date YYYY-MM-DD|null, only for po_delay/supplier_amendment intent>,
  "proposed_new_price": <number|null, only for price_update/supplier_amendment intent>,
  "proposed_new_lead_time_days": <int|null, only for supplier_amendment intent>,
  "customer_id": <string|null, e.g. "C00001" if explicitly stated>,
  "customer_name": <string|null, company name of the customer when sales-side>,
  "customer_po_reference": <string|null, the customer's own PO number if quoted>,
  "quote_reference": <string|null, ONLY if the email cites a specific quote/MOQ deal (e.g. "per quote Q-12345", "as quoted on 12 March", "MOQ pricing per our agreement"). Leave null for normal online orders.>
}}

Intent guidance:
- TO HEADER MATTERS: if To: contains "sales@" the email is sales-side. If "procurement@" it's procurement-side.
- "procurement_request": internal user asks us to buy something from a supplier
- "po_delay": supplier notifies about a delivery delay on an existing PO. Set referenced_po + proposed_new_date.
- "price_update": supplier proposes a price change ONLY (no other amendments). Set referenced_material + proposed_new_price.
- "supplier_amendment": supplier proposes BOTH a price change AND a lead-time change in one email. Set all three: proposed_new_price, proposed_new_lead_time_days, referenced_material.
- "sales_order" / "b2b_order": business customer placing an order. Use "b2b_order" if customer_id is given.
- "retail_consumer_order": individual consumer (personal email, residential delivery, small qty).
- "customer_enquiry": customer asks about stock / pricing / availability with NO commitment to buy yet.
- "status_check": asking about the status of an existing request
- "other": none of the above

Rules:
- Never invent prices, PO numbers, or material codes. Use null if not present.
- urgency = "critical" only if email explicitly says outage/blocking.
- raw_summary is the one-line view a human approver will see — make it specific.
- For sales-side intents, populate customer_id / customer_name when stated.

EMAIL:
---
{email_body}
---
"""


def parse_email(email_body: str, correlation_id: str, case_id: str) -> ParsedEmail:
    audit.log_event(correlation_id, "email_agent", "parse_started",
                    {"email_length": len(email_body)}, case_id=case_id)

    try:
        raw = llm.call_json(
            PROMPT_TEMPLATE.format(email_body=email_body),
            system_instruction=SYSTEM_INSTRUCTION,
        )
    except Exception as e:
        audit.log_event(correlation_id, "email_agent", "parse_failed",
                        {"error": str(e)}, case_id=case_id)
        raise

    requester_data = raw.get("requester") or {}
    requester = Requester(
        name=requester_data.get("name") or "Unknown",
        email=requester_data.get("email") or "unknown@example.com",
        department=requester_data.get("department"),
        inferred_role=requester_data.get("inferred_role"),
    )

    items: list[LineItem] = []
    total = Decimal("0")
    for item_data in raw.get("items") or []:
        unit_price = Decimal(str(item_data.get("unit_price") or 0))
        qty = int(item_data.get("quantity") or 1)
        line_total = Decimal(str(item_data.get("line_total") or unit_price * qty))
        vendor_name = item_data.get("vendor_name")
        vendor = mock_sap.lookup_vendor(vendor_name)
        items.append(LineItem(
            description=item_data.get("description", ""),
            category=item_data.get("category", "other"),
            quantity=qty,
            unit_price=unit_price,
            line_total=line_total,
            vendor_name=vendor_name,
            vendor_id=vendor["vendor_id"] if vendor else None,
            material_id=item_data.get("material_id"),
        ))
        total += line_total

    llm_total = raw.get("total_amount")
    total_amount = Decimal(str(llm_total)) if llm_total is not None else total

    proposed_new_price = raw.get("proposed_new_price")
    if proposed_new_price is not None:
        proposed_new_price = Decimal(str(proposed_new_price))

    proposed_new_lt = raw.get("proposed_new_lead_time_days")
    if proposed_new_lt is not None:
        try:
            proposed_new_lt = int(proposed_new_lt)
        except (ValueError, TypeError):
            proposed_new_lt = None

    parsed = ParsedEmail(
        email_id=str(uuid4()),
        intent=raw.get("intent") or "other",
        confidence=float(raw.get("confidence") or 0.0),
        requester=requester,
        items=items,
        total_amount=total_amount,
        currency=raw.get("currency") or "AUD",
        urgency=raw.get("urgency") or "normal",
        justification=raw.get("justification"),
        cost_center=raw.get("cost_center"),
        needed_by=raw.get("needed_by") or None,
        raw_summary=raw.get("raw_summary") or "(no summary)",
        parser_notes=raw.get("parser_notes"),
        referenced_po=raw.get("referenced_po"),
        referenced_material=raw.get("referenced_material"),
        proposed_new_date=raw.get("proposed_new_date") or None,
        proposed_new_price=proposed_new_price,
        proposed_new_lead_time_days=proposed_new_lt,
        customer_id=raw.get("customer_id"),
        customer_name=raw.get("customer_name"),
        customer_email=requester.email if (raw.get("intent") or "").startswith(("sales", "b2b", "retail", "customer")) else None,
        customer_po_reference=raw.get("customer_po_reference"),
        quote_reference=raw.get("quote_reference"),
    )

    audit.log_event(correlation_id, "email_agent", "parse_completed", {
        "intent": parsed.intent, "confidence": parsed.confidence,
        "item_count": len(parsed.items),
        "total_amount": str(parsed.total_amount),
        "referenced_po": parsed.referenced_po,
        "summary": parsed.raw_summary,
    }, case_id=case_id)

    return parsed
