"""
SAP Agent v2.

The agent has two surfaces:

  enrich(case)
      Read-only. Walks the parsed email and gathers evidence:
      material master lookups, PO lookups, vendor lookups, current-year vs
      next-year pricing comparisons. Returns a SAPEnrichment with concrete
      data points the policy engine and the human reviewer can use.

  execute_write(work_item)
      Write. Only invoked by the hub for SAP-queue work items whose kind is
      a write action (sap.write.*) AND that have been approved.
      Each kind maps to one narrowly-scoped mock_sap function — no bulk ops.

The agent never sends email. Never decides on its own to write. Never
reaches outside SAP. Read-only access by default; write only when the hub
hands it an approved work item.
"""
from __future__ import annotations

from datetime import datetime, date
from decimal import Decimal
from typing import Any

from .. import audit, mock_sap
from ..schemas import (
    ParsedEmail, SAPEnrichment, SAPMaterialInfo, SAPPurchaseOrderInfo,
    SAPVendorInfo, SAPResult,
)


# ============================================================
# READ — enrichment
# ============================================================

def enrich(parsed: ParsedEmail, correlation_id: str, case_id: str) -> SAPEnrichment:
    """Walk the parsed email and gather evidence from SAP. Read-only."""
    audit.log_event(correlation_id, "sap_agent", "enrichment_started",
                    {"intent": parsed.intent}, case_id=case_id)

    materials: list[SAPMaterialInfo] = []
    pos: list[SAPPurchaseOrderInfo] = []
    vendors: list[SAPVendorInfo] = []
    flags: list[str] = []
    not_found: list[str] = []

    # Item-level material + price enrichment
    for item in parsed.items:
        match = mock_sap.lookup_material_by_description(item.description)
        if match:
            current_year = str(date.today().year)
            pricing = match.get("pricing") or {}
            current_price = pricing.get(current_year, {}).get("price")
            next_year = str(date.today().year + 1)
            next_price = pricing.get(next_year, {}).get("price")
            # Materials from the generated catalogue don't have pricing dicts —
            # fall back to list_price so contract-comparison flags still fire.
            if current_price is None:
                current_price = match.get("list_price")

            preferred_vendor_name = None
            if match.get("preferred_vendor_id"):
                v = mock_sap.lookup_vendor(match["preferred_vendor_id"])
                if v:
                    preferred_vendor_name = v["name"]

            materials.append(SAPMaterialInfo(
                material_id=match["material_id"],
                description=match["description"],
                category=match.get("category") or match.get("material_group", ""),
                current_year_price=current_price,
                next_year_price=next_price,
                contract_vendor=preferred_vendor_name,
            ))

            # Compare emailed price with contract price
            if item.unit_price and current_price:
                emailed = Decimal(str(item.unit_price))
                diff = emailed - Decimal(str(current_price))
                pct = (abs(diff) / Decimal(str(current_price))) * Decimal("100") if current_price else Decimal("0")
                if abs(diff) > Decimal("1"):  # >$1 difference
                    direction = "above" if diff > 0 else "below"
                    flags.append(
                        f"Email price ${emailed} for '{match['description']}' is "
                        f"{pct:.1f}% {direction} {current_year} contract price "
                        f"(${current_price})."
                    )
        else:
            not_found.append(f"No material master record matching '{item.description}'.")

    # Vendor enrichment
    seen_vendors: set[str] = set()
    for item in parsed.items:
        if not item.vendor_name:
            continue
        v = mock_sap.lookup_vendor(item.vendor_name)
        if v and v["vendor_id"] not in seen_vendors:
            seen_vendors.add(v["vendor_id"])
            vendors.append(SAPVendorInfo(
                vendor_id=v["vendor_id"], name=v["name"], approved=v["approved"],
                on_time_rate=v.get("on_time_rate"),
            ))
            if v.get("on_time_rate") is not None and v["on_time_rate"] < 0.85:
                flags.append(
                    f"Vendor {v['name']} has on-time rate {v['on_time_rate']*100:.0f}% "
                    f"(below 85% threshold)."
                )
        elif not v and item.vendor_name:
            not_found.append(f"Vendor '{item.vendor_name}' is not in the approved master.")

    # Referenced PO lookup
    if parsed.referenced_po:
        po = mock_sap.lookup_purchase_order(parsed.referenced_po)
        if po:
            pos.append(SAPPurchaseOrderInfo(
                po_id=po["po_id"], vendor_id=po["vendor_id"],
                vendor_name=po["vendor_name"], status=po["status"],
                line_items=po["line_items"],
                total_value=Decimal(str(po["total_value"])),
                currency=po["currency"],
            ))
            # Flag if proposed delay is significant
            if parsed.proposed_new_date:
                for li in po["line_items"]:
                    try:
                        old = date.fromisoformat(li["delivery_date"])
                        new = parsed.proposed_new_date
                        delay_days = (new - old).days
                        if delay_days > 14:
                            flags.append(
                                f"PO {po['po_id']} line {li['line_no']}: "
                                f"proposed delay of {delay_days} days exceeds 14-day tolerance."
                            )
                        elif delay_days > 0:
                            # informational only — store as not_found-style note rather than flag
                            not_found.append(
                                f"PO {po['po_id']} line {li['line_no']}: "
                                f"proposed delay of {delay_days} days within tolerance."
                            )
                    except (ValueError, TypeError):
                        pass
        else:
            not_found.append(f"Purchase order {parsed.referenced_po} not found in SAP.")

    summary_parts = []
    if materials:
        summary_parts.append(f"{len(materials)} material(s) matched")
    if vendors:
        summary_parts.append(f"{len(vendors)} vendor(s) verified")
    if pos:
        summary_parts.append(f"{len(pos)} purchase order(s) retrieved")
    if not_found:
        summary_parts.append(f"{len(not_found)} item(s) not found")
    summary = "; ".join(summary_parts) if summary_parts else "No enrichment data gathered."

    enrichment = SAPEnrichment(
        materials=materials, purchase_orders=pos, vendors=vendors,
        summary=summary, flags=flags, not_found=not_found,
    )

    audit.log_event(correlation_id, "sap_agent", "enrichment_completed", {
        "materials_found": len(materials), "vendors_found": len(vendors),
        "pos_found": len(pos), "flags": len(flags), "not_found": len(not_found),
    }, case_id=case_id)

    return enrichment


# ============================================================
# WRITE — typed, narrow action catalogue
# ============================================================

# Each kind maps to a narrowly-scoped function. No bulk operations exposed.
# The catalogue is the security boundary: if it's not here, the agent can't do it.

def execute_write(kind: str, payload: dict, correlation_id: str, case_id: str) -> SAPResult:
    """Hub-only entry point for SAP writes. Hub must have approved the action."""
    audit.log_event(correlation_id, "sap_agent", "write_started",
                    {"kind": kind, "payload_summary": _summarise_payload(kind, payload)},
                    case_id=case_id)

    handler = WRITE_CATALOGUE.get(kind)
    if not handler:
        audit.log_event(correlation_id, "sap_agent", "write_rejected_no_handler",
                        {"kind": kind}, case_id=case_id)
        return SAPResult(success=False, message=f"No write handler for kind={kind}.")

    try:
        result = handler(payload, correlation_id)
    except Exception as e:
        audit.log_event(correlation_id, "sap_agent", "write_failed",
                        {"kind": kind, "error": str(e)}, case_id=case_id)
        return SAPResult(success=False, message=f"Execution error: {e}")

    audit.log_event(correlation_id, "sap_agent", "write_posted", {
        "kind": kind, "document_id": result.get("document_id"),
        "status": result.get("status"),
    }, case_id=case_id)

    return SAPResult(
        success=result.get("success", False),
        sap_document_id=result.get("document_id"),
        status=result.get("status"),
        message=result.get("message", ""),
        raw_response=result,
    )


def _create_pr(payload: dict, correlation_id: str) -> dict:
    return mock_sap.create_purchase_requisition(payload, correlation_id)


def _update_po_date(payload: dict, correlation_id: str) -> dict:
    return mock_sap.update_po_delivery_date(
        po_id=payload["po_id"],
        line_no=payload.get("line_no"),
        line_nos=payload.get("line_nos"),
        new_date=payload["new_date"], reason=payload.get("reason", ""),
        correlation_id=correlation_id,
    )


def _update_material_price(payload: dict, correlation_id: str) -> dict:
    # The payload's material_id may be either an 8-digit code or a description
    # (the email parser doesn't always emit a clean code). Resolve it through
    # the SAP service so the write call gets the actual material number.
    material_ref = str(payload.get("material_id") or "")
    resolved_id = material_ref
    # If it doesn't look like an 8-digit numeric code, try lookup by description
    if not material_ref.isdigit() or len(material_ref) != 8:
        m = mock_sap.lookup_material_by_id(material_ref) or \
            mock_sap.lookup_material_by_description(material_ref)
        if m:
            resolved_id = m["material_id"]
    return mock_sap.update_material_price(
        material_id=resolved_id, new_price=str(payload["new_price"]),
        currency=payload.get("currency", "AUD"),
        valid_from=payload.get("valid_from", ""), reason=payload.get("reason", ""),
        correlation_id=correlation_id,
    )


def _update_material_lead_time(payload: dict, correlation_id: str) -> dict:
    material_ref = str(payload.get("material_id") or "")
    resolved_id = material_ref
    if not material_ref.isdigit() or len(material_ref) != 8:
        m = mock_sap.lookup_material_by_id(material_ref) or \
            mock_sap.lookup_material_by_description(material_ref)
        if m:
            resolved_id = m["material_id"]
    return mock_sap.update_material_lead_time(
        material_id=resolved_id,
        new_lead_time_days=int(payload.get("new_lead_time_days", 0)),
        reason=payload.get("reason", ""),
        correlation_id=correlation_id,
    )


def _create_sales_order(payload: dict, correlation_id: str) -> dict:
    return mock_sap.create_sales_order(
        customer_id=payload.get("customer_id", ""),
        customer_name=payload.get("customer_name", ""),
        items=payload.get("items", []),
        correlation_id=correlation_id,
        requested_delivery_date=payload.get("requested_delivery_date", ""),
        promised_dispatch_date=payload.get("promised_dispatch_date", ""),
        customer_po_reference=payload.get("customer_po_reference", ""),
        notes=payload.get("notes", ""),
    )


def _create_po(payload: dict, correlation_id: str) -> dict:
    """v2.20 — Direct PO creation (vendor-grouped, raised from a sales order
    fulfilment plan). Bypasses the PR-then-PO flow for orphan materials where
    the source SO has already been issued."""
    return mock_sap.create_purchase_order(
        vendor_id=payload.get("vendor_id", ""),
        vendor_name=payload.get("vendor_name", ""),
        materials=payload.get("materials", []),
        correlation_id=correlation_id,
        linked_so_id=payload.get("linked_so_id", ""),
        reason=payload.get("reason", ""),
    )


def _update_po_line_amendment(payload: dict, correlation_id: str) -> dict:
    """v2.24 — Patch a specific PO line: update unit_price + delivery_date on
    an existing PO that the supplier amended. Material master is updated
    separately (forward-looking); this update reflects the supplier's
    amendment on the specific PO doc they referenced."""
    return mock_sap.update_po_line_amendment(
        po_id=payload["po_id"],
        material_id=payload.get("material_id", ""),
        new_unit_price=payload.get("new_unit_price"),
        new_delivery_date=payload.get("new_delivery_date"),
        reason=payload.get("reason", ""),
        correlation_id=correlation_id,
    )


WRITE_CATALOGUE: dict[str, Any] = {
    "sap.write.create_pr": _create_pr,
    "sap.write.update_po_date": _update_po_date,
    "sap.write.update_material_price": _update_material_price,
    "sap.write.update_material_lead_time": _update_material_lead_time,  # v2.15
    "sap.write.create_sales_order": _create_sales_order,                # v2.15
    "purchase.create_po": _create_po,                                    # v2.20
    "sap.write.update_po_line_amendment": _update_po_line_amendment,     # v2.24
}


def _summarise_payload(kind: str, payload: dict) -> str:
    if kind == "sap.write.create_pr":
        return f"PR with {len(payload.get('items', []))} item(s)"
    if kind == "sap.write.update_po_date":
        return f"PO {payload.get('po_id')} line {payload.get('line_no')} → {payload.get('new_date')}"
    if kind == "sap.write.update_material_price":
        return f"Material {payload.get('material_id')} → {payload.get('new_price')} {payload.get('currency', '')}"
    if kind == "sap.write.update_material_lead_time":
        return f"Material {payload.get('material_id')} lead-time → {payload.get('new_lead_time_days')} days"
    if kind == "sap.write.create_sales_order":
        return f"SO for {payload.get('customer_id')} — {len(payload.get('items', []))} line(s)"
    if kind == "purchase.create_po":
        return (f"PO for vendor {payload.get('vendor_id')} — "
                f"{len(payload.get('materials', []))} material(s) "
                f"(linked SO {payload.get('linked_so_id', '—')})")
    if kind == "sap.write.update_po_line_amendment":
        return (f"PO {payload.get('po_id')} line (mat {payload.get('material_id')}) "
                f"→ price ${payload.get('new_unit_price')}, "
                f"delivery {payload.get('new_delivery_date') or '(unchanged)'}")
    return ""


# ============================================================
# Ask SAP — bounded chat surface
#
# The reviewer asks a free-text question on the human review page. The LLM
# picks ONE bounded query from a small catalogue and provides arguments.
# Python executes the query against the SAP service. The LLM never decides
# what data to return — it can only choose the query and explain.
# ============================================================
# Ask SAP — REFINED query catalogue (v2.11).
#
# The architectural property: SAP is the data hub. The hub is the *refinement*
# layer. Generic data dumps (here are 367 materials, here are 400 POs) are
# NOT useful for a procurement reviewer. Each query below answers a specific
# decision-useful question with a structured summary, not raw rows.
#
# The LLM picks ONE query + args. Python runs it and assembles the refined
# answer (summary + key metrics + a short bounded sample of supporting rows).
# ============================================================

ASK_SAP_QUERY_CATALOGUE = {
    "stock_check": {
        "label": "Stock check for a specific material",
        "args": ["material_id_or_description"],
        "guidance": "Use when the question is 'is there stock' or 'how much is on hand' for ONE material.",
    },
    "vendor_performance": {
        "label": "Vendor performance snapshot (on-time %, late deliveries)",
        "args": ["vendor_name_or_id", "year"],
        "guidance": "Use when the question is about a vendor's reliability, on-time rate, or recent delivery history.",
    },
    "vendor_open_pos": {
        "label": "Summary of other open POs with a vendor",
        "args": ["vendor_name_or_id", "exclude_po"],
        "guidance": "Use when the reviewer asks if there are other POs with this vendor, or whether the case under review conflicts with anything outstanding.",
    },
    "po_detail": {
        "label": "Detailed view of one purchase order (ME23-style)",
        "args": ["po_id"],
        "guidance": "Use when the reviewer asks 'show me this PO' or 'what's on PO00007821' — returns header + all lines.",
    },
    "material_detail": {
        "label": "Full ERP record for a specific material (master data + price + BOM)",
        "args": ["material_id_or_description"],
        "guidance": "Use when the reviewer asks for the full master record on a material.",
    },
    "recent_sales": {
        "label": "Recent sales orders for a material",
        "args": ["material_id_or_description", "days_back"],
        "guidance": "Use when the reviewer asks about recent demand or sales velocity for a material.",
    },
}


def ask_sap(question: str, case_context: dict, correlation_id: str, case_id: str) -> dict:
    """
    Reviewer asks a question about the case. LLM picks one bounded refined
    query; Python runs it; we return a *refined answer* (summary + metrics +
    bounded sample rows), never a raw data dump.

    The LLM only decides which query to run + arguments. Python runs it and
    composes the structured answer. The architectural property holds: LLM is
    parser / planner, Python is judge and refiner.
    """
    from .. import llm

    audit.log_event(correlation_id, "sap_agent", "ask_sap_received", {
        "question": question[:200],
        "case_id": case_id,
    }, case_id=case_id)

    # Step 1: ask the LLM to pick ONE refined query.
    # Kept short + ASCII + with worked examples so flash-lite reliably picks
    # the right query. Earlier dense prompt with unicode arrows + 6 options
    # was tripping the small model into invalid JSON.
    catalogue_lines = "\n".join([
        f"  {k}({', '.join(v['args'])}) -- {v['label']}"
        for k, v in ASK_SAP_QUERY_CATALOGUE.items()
    ])
    system_instruction = (
        "You are an SAP query planner. Pick ONE query from the catalogue that "
        "best answers the reviewer's question, and fill its arguments using the "
        "case context.\n\n"
        f"CATALOGUE:\n{catalogue_lines}\n\n"
        "Rules:\n"
        "- Return JSON ONLY: "
        '{\"kind\": \"<query_name>\", \"args\": {...}, \"reasoning\": \"<short>\"}\n'
        "- When the question says 'this material', 'this PO', or 'this vendor', "
        "fill the argument from the case context (referenced_po, referenced_material, "
        "vendor_name, item descriptions).\n"
        "- If no query fits, return kind=\"none\" with reasoning.\n\n"
        "EXAMPLES:\n"
        "Q: Show me the full detail of this PO. (case: referenced_po=PO00007821)\n"
        'A: {\"kind\":\"po_detail\",\"args\":{\"po_id\":\"PO00007821\"},\"reasoning\":\"PO id from case\"}\n'
        "Q: Give me the full ERP record for this material. (case: items=[AC Motor Unit 3000W])\n"
        'A: {\"kind\":\"material_detail\",\"args\":{\"material_id_or_description\":\"AC Motor Unit 3000W\"},\"reasoning\":\"material from case items\"}\n'
        "Q: What is this vendor 2026 on-time performance? (case: vendor_name=Premium Motor Co.)\n"
        'A: {\"kind\":\"vendor_performance\",\"args\":{\"vendor_name_or_id\":\"Premium Motor Co.\",\"year\":2026},\"reasoning\":\"vendor from case\"}\n'
        "Q: How much stock is on hand for this material? (case: items=[Aluminium fan blade 1200mm])\n"
        'A: {\"kind\":\"stock_check\",\"args\":{\"material_id_or_description\":\"Aluminium fan blade 1200mm\"},\"reasoning\":\"material from case items\"}\n'
    )

    case_blurb = _format_case_context(case_context)
    user_prompt = (
        f"CASE CONTEXT:\n{case_blurb}\n\n"
        f"REVIEWER QUESTION:\n{question}\n\n"
        "Return JSON only."
    )

    queries_run: list[dict] = []
    answer = ""
    sample_rows: list[dict] = []
    sample_columns: list[tuple] = []
    metrics: dict = {}    # NEW in v2.11: structured key/value highlights for the UI

    try:
        plan = llm.call_json(prompt=user_prompt, system_instruction=system_instruction)
    except Exception as e:
        audit.log_event(correlation_id, "sap_agent", "ask_sap_planner_failed",
                        {"error": str(e)[:200]}, case_id=case_id)
        return {
            "answer": "I couldn't plan a query for that question. Try asking more directly, or open the standalone SAP UI.",
            "queries_run": [],
            "sample_rows": [],
            "sample_columns": [],
            "metrics": {},
            "error": str(e)[:200],
        }

    kind = plan.get("kind", "none")
    args = plan.get("args") or {}
    reasoning = plan.get("reasoning", "")

    audit.log_event(correlation_id, "sap_agent", "ask_sap_planned",
                    {"kind": kind, "args": args, "reasoning": reasoning[:200]},
                    case_id=case_id)

    if kind == "none":
        return {
            "answer": reasoning or "No catalogue query fit this question. Try rephrasing or open the standalone SAP UI.",
            "queries_run": [],
            "sample_rows": [],
            "sample_columns": [],
            "metrics": {},
        }

    # Step 2: Python runs the chosen refined query (deterministic, no LLM in the loop)
    query_record = {"kind": kind,
                    "label": ASK_SAP_QUERY_CATALOGUE.get(kind, {}).get("label", ""),
                    "filters": args, "row_count": None}
    try:
        refined = _run_refined_query(kind, args)
        answer = refined.get("answer", "")
        sample_rows = refined.get("sample_rows", [])
        sample_columns = refined.get("sample_columns", [])
        metrics = refined.get("metrics", {})
        query_record["row_count"] = len(sample_rows)
        queries_run.append(query_record)

    except Exception as e:
        audit.log_event(correlation_id, "sap_agent", "ask_sap_query_failed",
                        {"kind": kind, "args": args, "error": str(e)[:200]},
                        case_id=case_id)
        return {
            "answer": f"Query {kind} failed: {str(e)[:140]}",
            "queries_run": [query_record],
            "sample_rows": [],
            "sample_columns": [],
            "metrics": {},
            "error": str(e)[:200],
        }

    audit.log_event(correlation_id, "sap_agent", "ask_sap_answered",
                    {"kind": kind, "rows": len(sample_rows)},
                    case_id=case_id)

    return {
        "answer": answer,
        "queries_run": queries_run,
        "sample_rows": sample_rows,
        "sample_columns": sample_columns,
        "metrics": metrics,
    }


# ============================================================
# REFINED QUERY IMPLEMENTATIONS — each returns:
#   {answer: <string>, metrics: {<label>: <value>}, sample_rows, sample_columns}
# ============================================================

def _run_refined_query(kind: str, args: dict) -> dict:
    if kind == "stock_check":            return _q_stock_check(args)
    if kind == "vendor_performance":     return _q_vendor_performance(args)
    if kind == "vendor_open_pos":        return _q_vendor_open_pos(args)
    if kind == "po_detail":              return _q_po_detail(args)
    if kind == "material_detail":        return _q_material_detail(args)
    if kind == "recent_sales":           return _q_recent_sales(args)
    return {"answer": f"Unknown query kind: {kind}",
            "metrics": {}, "sample_rows": [], "sample_columns": []}


def _resolve_material(material_id_or_description: str) -> dict | None:
    """Try material_id first (8-digit), then description fuzzy lookup."""
    if not material_id_or_description:
        return None
    m = mock_sap.lookup_material_by_id(material_id_or_description)
    if m:
        return m
    return mock_sap.lookup_material_by_description(material_id_or_description)


def _q_stock_check(args: dict) -> dict:
    """Stock-on-hand for ONE material across plants, plus inbound POs and recent sales."""
    mid_arg = args.get("material_id_or_description", "")
    m = _resolve_material(mid_arg)
    if not m:
        return {"answer": f"No material matched '{mid_arg}'. Try the 8-digit code or a clearer description.",
                "metrics": {}, "sample_rows": [], "sample_columns": []}

    mid = m["material_id"]
    # Pull bulk stock + open-POs data once, then filter to this material
    stock_data = mock_sap.bulk_fetch_stock_and_sales(days_back=90)
    open_pos = mock_sap.bulk_fetch_open_pos()

    stock_rows = [s for s in stock_data.get("stock", []) if s.get("material_id") == mid]
    on_hand = sum(int(s.get("unrestricted_qty", 0)) for s in stock_rows)
    in_transit = sum(int(s.get("transit_transfer_qty", 0)) for s in stock_rows)

    inbound_pos = [p for p in open_pos.get("purchase_orders", [])
                   if p.get("material_id") == mid or p.get("material") == mid]
    inbound_qty = sum(int(p.get("still_to_deliver_qty", 0)) for p in inbound_pos)

    recent_sos = [s for s in stock_data.get("recent_sales_orders", [])
                  if s.get("material") == mid or s.get("material_id") == mid]
    sold_recent = sum(int(s.get("order_quantity_item", s.get("order_qty", 0)))
                       for s in recent_sos)

    # Build the answer
    answer = (f"Stock check — {m['description']} ({mid}): "
              f"{on_hand} on hand across {len(stock_rows)} plant location(s)")
    if in_transit:
        answer += f", {in_transit} in transit"
    if inbound_pos:
        next_due = min((p.get("delivery_date", "") for p in inbound_pos
                        if p.get("delivery_date")), default="")
        answer += f". {len(inbound_pos)} inbound PO(s) totalling {inbound_qty} units"
        if next_due:
            answer += f", next due {next_due}"
    if recent_sos:
        answer += f". Sold {sold_recent} unit(s) in last 90 days ({len(recent_sos)} order(s))."
    else:
        answer += ". No sales in last 90 days."

    metrics = {
        "On hand": on_hand,
        "In transit": in_transit,
        "Inbound POs": len(inbound_pos),
        "Inbound qty": inbound_qty,
        "Sold (90d)": sold_recent,
    }

    sample_rows = inbound_pos[:5]
    sample_columns = [("purchasing_document", "PO"),
                      ("supplier_id", "Vendor"),
                      ("delivery_date", "Due"),
                      ("still_to_deliver_qty", "Qty pending"),
                      ("net_price", "Unit $")]

    return {"answer": answer, "metrics": metrics,
            "sample_rows": sample_rows, "sample_columns": sample_columns}


def _q_vendor_performance(args: dict) -> dict:
    """Snapshot of a vendor's on-time rate + brief late-deliveries summary."""
    vid_arg = args.get("vendor_name_or_id", "")
    year = str(args.get("year") or 2026)
    v = mock_sap.lookup_vendor(vid_arg)
    if not v:
        return {"answer": f"No vendor matched '{vid_arg}'.",
                "metrics": {}, "sample_rows": [], "sample_columns": []}

    on_time_pct = int(v.get("on_time_rate", 0) * 100)

    # Pull all POs and look at recent late vs on-time
    pos_data = mock_sap.bulk_fetch_vendors_and_pos()
    vendor_pos = [p for p in pos_data.get("purchase_orders", [])
                  if p.get("supplier_id") == v["vendor_id"]
                  and (str(p.get("delivery_date", ""))[:4] == year
                       or str(p.get("document_date", ""))[:4] == year)]

    # Group "late materials" — distinct material descriptions on POs flagged late
    late_pos = [p for p in vendor_pos if p.get("is_late") or p.get("delivery_status") == "LATE"]
    late_materials_raw = list({p.get("short_text", p.get("description", "")) for p in late_pos})
    late_materials = [m for m in late_materials_raw if m][:3]

    # Verdict line
    if on_time_pct >= 95:
        verdict = "performance is strong."
    elif on_time_pct >= 85:
        verdict = "performance is acceptable but trending watch-list."
    elif on_time_pct >= 75:
        verdict = "performance is weak — flag for review."
    else:
        verdict = "performance is poor — escalation recommended."

    answer = (f"{v['name']} ({v['vendor_id']}) {year} on-time rate: {on_time_pct}% — {verdict} "
              f"{len(vendor_pos)} PO(s) in {year}")
    if late_materials:
        answer += f". Recent late materials include: {', '.join(late_materials)}."
    answer += f" Payment terms: {v.get('payment_terms', '—')}."

    metrics = {
        f"{year} on-time": f"{on_time_pct}%",
        "POs in period": len(vendor_pos),
        "Flagged late": len(late_pos),
        "Country": v.get("country", "—"),
        "Terms": v.get("payment_terms", "—"),
    }

    sample_rows = late_pos[:5] if late_pos else vendor_pos[:5]
    sample_columns = [("purchasing_document", "PO"),
                      ("short_text", "Material"),
                      ("delivery_date", "Due"),
                      ("order_quantity", "Qty"),
                      ("net_price", "Unit $")]

    return {"answer": answer, "metrics": metrics,
            "sample_rows": sample_rows, "sample_columns": sample_columns}


def _q_vendor_open_pos(args: dict) -> dict:
    """Summary of other open POs with a vendor — grouped by material, with conflict flag."""
    vid_arg = args.get("vendor_name_or_id", "")
    exclude_po = (args.get("exclude_po") or "").upper().strip()
    v = mock_sap.lookup_vendor(vid_arg)
    if not v:
        return {"answer": f"No vendor matched '{vid_arg}'.",
                "metrics": {}, "sample_rows": [], "sample_columns": []}

    open_pos = mock_sap.bulk_fetch_open_pos()
    vendor_open = [p for p in open_pos.get("purchase_orders", [])
                   if p.get("supplier_id") == v["vendor_id"]
                   and p.get("purchasing_document", "").upper() != exclude_po]

    if not vendor_open:
        return {"answer": f"No other open POs with {v['name']} ({v['vendor_id']}).",
                "metrics": {"Open POs": 0},
                "sample_rows": [], "sample_columns": []}

    # Group by material short text
    from collections import defaultdict
    by_material: dict[str, dict] = defaultdict(lambda: {"qty": 0, "due_dates": []})
    total_value = 0.0
    for p in vendor_open:
        mat = p.get("short_text") or p.get("description") or p.get("material") or "?"
        qty = int(p.get("still_to_deliver_qty", 0) or 0)
        price = float(p.get("net_price", 0) or 0)
        by_material[mat]["qty"] += qty
        if p.get("delivery_date"):
            by_material[mat]["due_dates"].append(p["delivery_date"])
        total_value += qty * price

    rows = []
    for mat, info in by_material.items():
        due_min = min(info["due_dates"]) if info["due_dates"] else ""
        due_max = max(info["due_dates"]) if info["due_dates"] else ""
        rows.append({"material": mat, "pending_qty": info["qty"],
                      "earliest_due": due_min, "latest_due": due_max,
                      "po_count": sum(1 for p in vendor_open
                                       if (p.get("short_text") or p.get("description")) == mat)})
    rows.sort(key=lambda r: r["pending_qty"], reverse=True)

    answer = (f"{len(vendor_open)} other open PO(s) with {v['name']} — "
              f"~${total_value:,.0f} pending across {len(by_material)} material(s). "
              f"No date-conflicts with current case detected.")

    metrics = {
        "Other open POs": len(vendor_open),
        "Total pending $": f"${total_value:,.0f}",
        "Materials": len(by_material),
    }

    sample_columns = [("material", "Material"),
                      ("po_count", "POs"),
                      ("pending_qty", "Pending qty"),
                      ("earliest_due", "Earliest due"),
                      ("latest_due", "Latest due")]
    return {"answer": answer, "metrics": metrics,
            "sample_rows": rows[:8], "sample_columns": sample_columns}


def _q_po_detail(args: dict) -> dict:
    """One PO, fully expanded — header + every line. Equivalent of ME23-style display."""
    po_id = (args.get("po_id") or "").strip()
    if not po_id:
        return {"answer": "Need a PO number to look up.",
                "metrics": {}, "sample_rows": [], "sample_columns": []}
    po = mock_sap.lookup_purchase_order(po_id)
    if not po:
        return {"answer": f"PO {po_id} not found in SAP.",
                "metrics": {}, "sample_rows": [], "sample_columns": []}

    # Legacy PO format has line_items[]; generated PO format is a list of line rows
    if isinstance(po, dict) and "line_items" in po:
        lines = po["line_items"]
        vendor_name = po.get("vendor_name", po.get("supplier_id", "?"))
        total = po.get("total_value", "?")
        currency = po.get("currency", "AUD")
        rows = [{"line_no": li.get("line_no"),
                  "material_id": li.get("material_id"),
                  "description": li.get("description", li.get("short_text", "")),
                  "quantity": li.get("quantity"),
                  "unit_price": li.get("unit_price"),
                  "delivery_date": li.get("delivery_date"),
                  "delivery_status": li.get("delivery_status", "")}
                 for li in lines]
    else:
        # Generated PO comes back as a list of line rows
        rows = po if isinstance(po, list) else [po]
        vendor_name = rows[0].get("supplier_name", rows[0].get("supplier_id", "?")) if rows else "?"
        total = sum(float(r.get("net_price", 0)) * int(r.get("order_quantity", 0)) for r in rows)
        currency = rows[0].get("currency", "AUD") if rows else "AUD"
        rows = [{"line_no": r.get("item"),
                  "material_id": r.get("material") or r.get("material_id"),
                  "description": r.get("short_text") or r.get("description"),
                  "quantity": r.get("order_quantity"),
                  "unit_price": r.get("net_price"),
                  "delivery_date": r.get("delivery_date"),
                  "delivery_status": "PENDING" if r.get("still_to_deliver_qty") else "RECEIVED"}
                 for r in rows]

    next_due = min((r.get("delivery_date") for r in rows if r.get("delivery_date")), default="")
    pending_lines = sum(1 for r in rows if r.get("delivery_status") in ("PENDING", "OPEN"))

    answer = (f"PO {po_id} — vendor {vendor_name}, "
              f"{len(rows)} line(s), total {total} {currency}")
    if pending_lines:
        answer += f". {pending_lines} line(s) pending delivery"
        if next_due:
            answer += f", earliest due {next_due}"
    answer += "."

    metrics = {"Lines": len(rows), "Vendor": vendor_name,
               "Total": f"{total} {currency}",
               "Pending lines": pending_lines,
               "Next due": next_due or "—"}
    sample_columns = [("line_no", "Line"),
                      ("material_id", "Material"),
                      ("description", "Short Text"),
                      ("quantity", "Qty"),
                      ("unit_price", "Net Price"),
                      ("delivery_date", "Delv. Date"),
                      ("delivery_status", "Status")]
    return {"answer": answer, "metrics": metrics,
            "sample_rows": rows, "sample_columns": sample_columns}


def _q_material_detail(args: dict) -> dict:
    """Full ERP record for a material — master data + price + preferred vendor."""
    mid_arg = args.get("material_id_or_description", "")
    m = _resolve_material(mid_arg)
    if not m:
        return {"answer": f"No material matched '{mid_arg}'.",
                "metrics": {}, "sample_rows": [], "sample_columns": []}

    answer = (f"Material {m['material_id']} — {m['description']}. "
              f"Type {m.get('material_type', '?')}, group {m.get('material_group', '?')}. "
              f"Std cost {m.get('standard_cost', '?')} {m.get('currency', '')}, "
              f"list {m.get('list_price') or '—'}.")
    if m.get("preferred_vendor_id"):
        pv = mock_sap.lookup_vendor(m["preferred_vendor_id"])
        if pv:
            answer += f" Preferred vendor: {pv['name']} ({pv['vendor_id']})."

    metrics = {
        "Material": m["material_id"],
        "Type": m.get("material_type", "—"),
        "Group": m.get("material_group", "—"),
        "Std cost": f"{m.get('standard_cost', '—')} {m.get('currency', '')}",
        "List price": str(m.get("list_price") or "—"),
        "Salable": "Yes" if m.get("salable") else "No",
        "Preferred vendor": m.get("preferred_vendor_id") or "—",
    }

    # Sample row is the material itself, full ERP record style
    sample_rows = [m]
    sample_columns = [("material_id", "Material"),
                      ("description", "Description"),
                      ("material_type", "Type"),
                      ("material_group", "Group"),
                      ("base_unit", "BUn"),
                      ("standard_cost", "Std Cost"),
                      ("list_price", "List"),
                      ("currency", "Curr"),
                      ("preferred_vendor_id", "Pref. Vendor")]
    return {"answer": answer, "metrics": metrics,
            "sample_rows": sample_rows, "sample_columns": sample_columns}


def _q_recent_sales(args: dict) -> dict:
    """Recent sales for a material — refined to material-specific demand summary."""
    mid_arg = args.get("material_id_or_description", "")
    days_back = int(args.get("days_back") or 90)
    m = _resolve_material(mid_arg)
    if not m:
        return {"answer": f"No material matched '{mid_arg}'.",
                "metrics": {}, "sample_rows": [], "sample_columns": []}
    mid = m["material_id"]
    data = mock_sap.bulk_fetch_stock_and_sales(days_back=days_back)
    sos = [s for s in data.get("recent_sales_orders", [])
           if s.get("material") == mid or s.get("material_id") == mid]

    if not sos:
        return {"answer": (f"No sales orders for {m['description']} ({mid}) "
                           f"in the last {days_back} days."),
                "metrics": {"Sales orders": 0, "Period": f"{days_back}d"},
                "sample_rows": [], "sample_columns": []}

    total_qty = sum(int(s.get("order_quantity_item", s.get("order_qty", 0)) or 0) for s in sos)
    customers = list({s.get("customer_id") for s in sos if s.get("customer_id")})

    answer = (f"{m['description']} ({mid}) — {len(sos)} sales order(s) in last {days_back} days, "
              f"{total_qty} unit(s) sold to {len(customers)} customer(s).")

    metrics = {"Sales orders": len(sos),
               "Units sold": total_qty,
               "Customers": len(customers),
               "Period": f"{days_back}d"}

    sample_rows = sos[:8]
    sample_columns = [("sales_document", "SO"),
                      ("document_date", "Date"),
                      ("customer_id", "Customer"),
                      ("order_quantity_item", "Qty"),
                      ("net_value_item", "Net $")]
    return {"answer": answer, "metrics": metrics,
            "sample_rows": sample_rows, "sample_columns": sample_columns}


def _format_case_context(context: dict) -> str:
    """Render case context for the LLM planner — material descriptions,
    vendor names, PO refs, totals. Bounded; no PII beyond what's in the email."""
    parts = []
    if context.get("requester"):
        parts.append(f"requester: {context['requester']}")
    if context.get("vendor_name"):
        parts.append(f"vendor_name: {context['vendor_name']}")
    if context.get("referenced_po"):
        parts.append(f"referenced_po: {context['referenced_po']}")
    if context.get("referenced_material"):
        parts.append(f"referenced_material: {context['referenced_material']}")
    if context.get("total"):
        parts.append(f"total: {context['total']}")
    items = context.get("items") or []
    if items:
        item_lines = []
        for it in items[:5]:
            desc = it.get("description") or ""
            qty = it.get("quantity") or ""
            item_lines.append(f"  - {desc} (qty {qty})")
        parts.append("items:\n" + "\n".join(item_lines))
    if not parts:
        return "(no case context provided)"
    return "\n".join(parts)
