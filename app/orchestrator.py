"""
The Hub. v2 orchestrator.

Pipeline (case-based):

  email body
    -> Email Agent (parse)
    -> Hub creates Case
    -> SAP Agent (enrich, read-only, free)
    -> Policy Engine (deterministic, with enrichment-derived rules)
    -> Hub spawns work items based on decision:
         auto_approve   -> 1 SAP write item   (+ optional confirmation draft)
         human_review   -> 1 Human work item  (+ optional clarification draft)
         reject         -> case closed, no items
    -> Audit log captures every step

The agents talk only to the hub. The hub is the only thing that decides.
"""
from __future__ import annotations

from datetime import datetime
from uuid import uuid4

from . import audit, db, mock_sap
from .agents import email_agent, email_draft_agent, inbox_agent, reviewer, sap_agent
from .policy import engine as policy_engine
from .schemas import (
    Case, CaseStatus, EmailContext, HubResult, ParsedEmail, PolicyEvaluation,
    SAPEnrichment, WorkItem,
)


def _now_iso() -> str:
    return datetime.utcnow().isoformat()


# v2.25 — Minimum Order Quantity (MOQ) overrides for materials commonly raised
# via the Purchase Creation queue. Real SAP material masters carry MOQ on the
# MARC view; we model a small targeted set here for the demo. When the
# fulfilment plan determines a material needs a new PO, the order quantity is
# rounded up to the MOQ so the supplier email and SAP PO reflect supplier
# minimum-batch rules rather than the bare customer-need quantity.
_MOQ_BY_MATERIAL: dict[str, int] = {
    "30000901": 10,  # AC Motor Unit 3000W — MOQ 10
    "30000903": 10,  # DC Motor Unit 1500W — MOQ 10
    "30000904": 5,   # EC Motor Drive Controller — MOQ 5
    "30000905": 10,  # Motor Mounting Bracket Heavy
}


def _moq_for(material_id: str) -> int:
    """Return the MOQ for a material, defaulting to 1 (i.e. no rounding)."""
    return _MOQ_BY_MATERIAL.get((material_id or "").strip(), 1)


# v2.25 — Attachment generation. When a supplier or customer email draft is
# spawned, the hub renders an HTML "attached document" representing the SAP
# doc (PO or SO) and stores it at static/attachments/{doc_id}.html. The draft
# payload then references it by URL so the email-draft UI shows it as a
# clickable attachment — closing the believability gap of a real procurement
# email that arrives with a PO PDF attached.

def _attachments_dir() -> str:
    import os
    from pathlib import Path
    base = Path(__file__).resolve().parent.parent / "static" / "attachments"
    os.makedirs(base, exist_ok=True)
    return str(base)


def _write_po_attachment_html(po_doc: dict, doc_id: str) -> tuple[str, str] | None:
    """Render a PO document as an HTML 'attachment'. Returns (url, filename)
    or None on failure."""
    import os
    if not po_doc or not doc_id:
        return None
    try:
        line_rows = []
        for ln in po_doc.get("line_items", []) or []:
            line_rows.append(
                "<tr>"
                f"<td>{ln.get('line_no', '—')}</td>"
                f"<td>{ln.get('material_id', '')}</td>"
                f"<td>{ln.get('description', '')}</td>"
                f"<td class='num'>{ln.get('quantity', 0)} {ln.get('unit', 'EA')}</td>"
                f"<td class='num'>${ln.get('unit_price', '0')}</td>"
                f"<td>{ln.get('delivery_date', '—')}</td>"
                "</tr>"
            )
        line_table = "\n".join(line_rows) or "<tr><td colspan='6'>(no lines)</td></tr>"
        html = _attachment_template(
            title=f"Purchase Order {doc_id}",
            kind="PURCHASE ORDER",
            doc_id=doc_id,
            counterparty_label="Vendor",
            counterparty_name=po_doc.get("vendor_name", po_doc.get("vendor_id", "—")),
            counterparty_id=po_doc.get("vendor_id", "—"),
            doc_date=po_doc.get("doc_date", "—"),
            total_value=po_doc.get("total_value", "—"),
            currency=po_doc.get("currency", "AUD"),
            expected_date_label="Expected delivery",
            expected_date=po_doc.get("expected_delivery_date", "—"),
            line_rows_html=line_table,
            ref_label="Linked sales order",
            ref_value=po_doc.get("linked_so_id", "—"),
        )
        path = os.path.join(_attachments_dir(), f"{doc_id}.html")
        with open(path, "w", encoding="utf-8") as f:
            f.write(html)
        return (f"/static/attachments/{doc_id}.html", f"{doc_id}.html")
    except Exception:
        return None


def _write_so_attachment_html(so_doc: dict, doc_id: str, fulfil: dict | None = None) -> tuple[str, str] | None:
    """Render a SO document as an HTML 'attachment'. Returns (url, filename)
    or None on failure."""
    import os
    if not so_doc or not doc_id:
        return None
    try:
        line_rows = []
        for ln in so_doc.get("line_items", []) or []:
            line_rows.append(
                "<tr>"
                f"<td>{ln.get('line_no', '—')}</td>"
                f"<td>{ln.get('material_id', '')}</td>"
                f"<td>{ln.get('description', '')}</td>"
                f"<td class='num'>{ln.get('quantity', 0)} {ln.get('unit', 'EA')}</td>"
                f"<td class='num'>${ln.get('unit_price', '0')}</td>"
                f"<td>{'✓' if not ln.get('back_order') else 'pending'}</td>"
                "</tr>"
            )
        line_table = "\n".join(line_rows) or "<tr><td colspan='6'>(no lines)</td></tr>"
        html = _attachment_template(
            title=f"Sales Order Confirmation {doc_id}",
            kind="SALES ORDER CONFIRMATION",
            doc_id=doc_id,
            counterparty_label="Customer",
            counterparty_name=so_doc.get("customer_name", so_doc.get("customer_id", "—")),
            counterparty_id=so_doc.get("customer_id", "—"),
            doc_date=so_doc.get("doc_date", "—"),
            total_value=so_doc.get("total_value", "—"),
            currency=so_doc.get("currency", "AUD"),
            expected_date_label="Promised dispatch",
            expected_date=so_doc.get("promised_dispatch_date") or (fulfil or {}).get("promised_dispatch_date", "—"),
            line_rows_html=line_table,
            ref_label="Customer PO reference",
            ref_value=so_doc.get("customer_po_reference", "—"),
        )
        path = os.path.join(_attachments_dir(), f"{doc_id}.html")
        with open(path, "w", encoding="utf-8") as f:
            f.write(html)
        return (f"/static/attachments/{doc_id}.html", f"{doc_id}.html")
    except Exception:
        return None


def _attachment_template(*, title: str, kind: str, doc_id: str,
                         counterparty_label: str, counterparty_name: str, counterparty_id: str,
                         doc_date: str, total_value: str, currency: str,
                         expected_date_label: str, expected_date: str,
                         line_rows_html: str,
                         ref_label: str, ref_value: str) -> str:
    """Shared styled HTML template for both PO and SO attachments."""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
  body {{ font-family: Inter, -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; max-width: 800px; margin: 2rem auto; padding: 0 1.5rem; color: #1f2937; background: #f9fafb; }}
  .doc {{ background: white; padding: 2.5rem; border: 1px solid #e5e7eb; border-radius: 4px; box-shadow: 0 1px 3px rgba(0,0,0,0.05); }}
  .doc-header {{ display: flex; justify-content: space-between; align-items: flex-start; border-bottom: 2px solid #1f2937; padding-bottom: 1rem; margin-bottom: 1.5rem; }}
  .doc-brand {{ font-size: 1.4rem; font-weight: 700; letter-spacing: -0.01em; }}
  .doc-kind {{ font-size: 0.75rem; font-weight: 600; letter-spacing: 0.08em; color: #6b7280; margin-top: 0.2rem; }}
  .doc-id {{ font-family: 'JetBrains Mono', 'SF Mono', Consolas, monospace; font-size: 1rem; color: #1f2937; font-weight: 600; }}
  .doc-date {{ font-size: 0.85rem; color: #6b7280; }}
  .doc-summary {{ display: grid; grid-template-columns: 1fr 1fr; gap: 1rem; margin-bottom: 1.5rem; }}
  .doc-field {{ }}
  .doc-field-label {{ font-size: 0.7rem; text-transform: uppercase; letter-spacing: 0.06em; color: #6b7280; margin-bottom: 0.2rem; }}
  .doc-field-val {{ font-size: 0.95rem; color: #1f2937; }}
  table {{ width: 100%; border-collapse: collapse; margin: 1.5rem 0; }}
  th {{ text-align: left; padding: 0.5rem 0.6rem; background: #f3f4f6; border-bottom: 2px solid #e5e7eb; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.04em; color: #4b5563; }}
  td {{ padding: 0.5rem 0.6rem; border-bottom: 1px solid #f3f4f6; font-size: 0.9rem; }}
  td.num, th.num {{ text-align: right; }}
  .doc-total {{ display: flex; justify-content: flex-end; margin-top: 1rem; font-size: 1.05rem; }}
  .doc-total-label {{ color: #6b7280; margin-right: 1rem; }}
  .doc-total-value {{ font-weight: 700; color: #1f2937; }}
  .doc-foot {{ margin-top: 2rem; padding-top: 1rem; border-top: 1px solid #e5e7eb; font-size: 0.78rem; color: #9ca3af; }}
</style>
</head>
<body>
  <div class="doc">
    <div class="doc-header">
      <div>
        <div class="doc-brand">Fanco Pty Ltd</div>
        <div class="doc-kind">{kind}</div>
      </div>
      <div style="text-align:right;">
        <div class="doc-id">{doc_id}</div>
        <div class="doc-date">{doc_date}</div>
      </div>
    </div>
    <div class="doc-summary">
      <div class="doc-field">
        <div class="doc-field-label">{counterparty_label}</div>
        <div class="doc-field-val"><strong>{counterparty_name}</strong> ({counterparty_id})</div>
      </div>
      <div class="doc-field">
        <div class="doc-field-label">{ref_label}</div>
        <div class="doc-field-val">{ref_value}</div>
      </div>
      <div class="doc-field">
        <div class="doc-field-label">{expected_date_label}</div>
        <div class="doc-field-val">{expected_date}</div>
      </div>
      <div class="doc-field">
        <div class="doc-field-label">Currency</div>
        <div class="doc-field-val">{currency}</div>
      </div>
    </div>
    <table>
      <thead>
        <tr>
          <th>Line</th><th>Material</th><th>Description</th>
          <th class="num">Qty</th><th class="num">Unit price</th><th>Status</th>
        </tr>
      </thead>
      <tbody>{line_rows_html}</tbody>
    </table>
    <div class="doc-total">
      <div class="doc-total-label">Total value</div>
      <div class="doc-total-value">${total_value} {currency}</div>
    </div>
    <div class="doc-foot">
      This document was generated by Fanco's procurement system from authoritative SAP data
      and is included as an attachment to the corresponding outbound email.
    </div>
  </div>
</body>
</html>"""


def _new_case(parsed: ParsedEmail, raw_body: str, correlation_id: str) -> Case:
    case = Case(
        case_id=str(uuid4()),
        correlation_id=correlation_id,
        created_at=datetime.utcnow(),
        updated_at=datetime.utcnow(),
        status="open",
        parsed_email=parsed,
        raw_email_body=raw_body,
    )
    db.insert_case(
        case_id=case.case_id, correlation_id=correlation_id,
        created_at=case.created_at.isoformat(),
        updated_at=case.updated_at.isoformat(),
        status=case.status,
        payload=case.model_dump(mode="json"),
        raw_email_body=raw_body,
    )
    return case


def _persist_case(case: Case, status: CaseStatus) -> None:
    case.status = status
    case.updated_at = datetime.utcnow()
    db.update_case(case.case_id, status, case.model_dump(mode="json"),
                   case.updated_at.isoformat())


def _spawn_work_item(case_id: str, queue: str, kind: str, payload: dict) -> WorkItem:
    now = datetime.utcnow()
    item = WorkItem(
        item_id=str(uuid4()), case_id=case_id, queue=queue, kind=kind,
        status="pending", created_at=now, updated_at=now, payload=payload,
    )
    db.insert_work_item(item.model_dump(mode="json"))
    return item


def process_email(email_body: str) -> HubResult:
    """End-to-end pipeline for one inbound email."""
    correlation_id = str(uuid4())

    audit.log_event(correlation_id, "hub", "pipeline_started",
                    {"email_preview": email_body[:120]})

    # 1. Parse
    case_id_placeholder = "pending"
    parsed = email_agent.parse_email(email_body, correlation_id, case_id_placeholder)

    # 2. Create case
    case = _new_case(parsed, email_body, correlation_id)
    audit.log_event(correlation_id, "hub", "case_created",
                    {"case_id": case.case_id, "intent": parsed.intent},
                    case_id=case.case_id)

    work_items: list[WorkItem] = []
    enrichment: SAPEnrichment = SAPEnrichment()

    # 3. Reject early if not actionable (skip enrichment + write)
    if parsed.intent in ("status_check", "other"):
        evaluation = policy_engine.evaluate(parsed)
        case.policy_evaluations.append(evaluation)
        _persist_case(case, "closed")
        case.final_outcome = f"Closed: {evaluation.reasoning}"
        audit.log_event(correlation_id, "hub", "case_closed_early",
                        {"reason": evaluation.reasoning}, case_id=case.case_id)
        return HubResult(
            correlation_id=correlation_id, case_id=case.case_id,
            parsed_email=parsed, policy_evaluation=evaluation,
            case_status="closed",
            summary=f"Case closed without action: {evaluation.reasoning}",
        )

    # 4. SAP enrichment (read-only — no policy gate needed)
    _persist_case(case, "enriching")
    enrichment = sap_agent.enrich(parsed, correlation_id, case.case_id)
    case.enrichment = enrichment

    # 4b. Inbox context (read-only, two-sources-of-truth filter)
    email_context = inbox_agent.gather_context(parsed, email_body, correlation_id, case.case_id)
    case.email_context = email_context

    # 5. Policy evaluation with both enrichments in the picture
    evaluation = policy_engine.evaluate(parsed, enrichment=enrichment,
                                         email_context=email_context)
    case.policy_evaluations.append(evaluation)
    audit.log_event(correlation_id, "policy_engine", "evaluation_done", {
        "decision": evaluation.decision,
        "matched_rule_count": len(evaluation.matched_rules),
        "violation_count": len(evaluation.violations),
    }, case_id=case.case_id)

    # 5a. v2.17 — ARCHITECTURAL INVERSION: for sales-side intents where the
    # customer used our portal pricing+lead times, the agent creates the SO in
    # SAP IMMEDIATELY (before human review). The hub's job from here is to
    # CONFIRM the SO (stock check, fulfilment plan, customer email) — not to
    # decide whether the SO should exist. The customer agreed to the deal by
    # placing the order; we just need to fulfil it correctly.
    auto_created_so_id: str | None = None
    if parsed.intent in ("sales_order", "b2b_order", "retail_consumer_order"):
        try:
            auto_created_so_id = _auto_create_sales_order(parsed, enrichment, correlation_id, case.case_id)
            if auto_created_so_id:
                # Snapshot the SO id on the case for downstream UI
                case.auto_created_so_id = auto_created_so_id
                audit.log_event(correlation_id, "hub", "sap_so_auto_created", {
                    "so_id": auto_created_so_id,
                    "rationale": "Customer used our portal pricing+lead times; agent issues SO immediately.",
                }, case_id=case.case_id)
        except Exception as e:
            audit.log_event(correlation_id, "hub", "sap_so_auto_create_failed",
                            {"error": str(e)}, case_id=case.case_id)

    # 5b. After processing, add this email to the inbox corpus so future
    # cases can reference it. Use the requester's email as `from`.
    from . import mock_inbox
    mock_inbox.add_email({
        "message_id": f"MSG-CASE-{case.case_id[:8]}",
        "from": parsed.requester.email,
        "to": "procurement@acme.com",
        "subject": parsed.raw_summary[:120],
        "body": email_body,
        "received_at": case.created_at.isoformat(),
        "doc_type": "processed",
    })

    # 6. Branch on decision and spawn work items
    if evaluation.decision == "reject":
        _persist_case(case, "closed")
        case.final_outcome = f"Rejected: {evaluation.reasoning}"
        audit.log_event(correlation_id, "hub", "rejected_by_policy",
                        {}, case_id=case.case_id)
        return HubResult(
            correlation_id=correlation_id, case_id=case.case_id,
            parsed_email=parsed, policy_evaluation=evaluation,
            enrichment=enrichment, email_context=email_context, case_status="closed",
            summary=f"Rejected by policy: {evaluation.reasoning}",
        )

    if evaluation.decision == "auto_approve":
        # Spawn an SAP write work item — v2.16 routes PR/PO creation to the
        # dedicated Purchase Creation queue so it gets the proper MD04-style
        # review UI; other writes stay in the generic SAP queue.
        write_kind, write_payload = _build_sap_write_payload(parsed, enrichment)
        if write_kind:
            target_queue = "purchase" if write_kind in ("sap.write.create_pr", "purchase.create_po") else "sap"
            sap_item = _spawn_work_item(case.case_id, target_queue, write_kind, write_payload)
            work_items.append(sap_item)
            audit.log_event(correlation_id, "hub", "spawned_sap_work_item", {
                "item_id": sap_item.item_id, "kind": write_kind, "queue": target_queue,
            }, case_id=case.case_id)

        # And a draft confirmation reply
        try:
            action_summary = _action_summary(write_kind, write_payload)
            draft = email_draft_agent.draft_action_confirmation(
                parsed, case.case_id, correlation_id, action_summary,
            )
            draft_item = _spawn_work_item(case.case_id, "email_draft",
                                          "email.draft.confirm",
                                          {"drafted_email": draft.model_dump(mode="json"),
                                           "action_summary": action_summary})
            work_items.append(draft_item)
            audit.log_event(correlation_id, "hub", "spawned_email_draft", {
                "item_id": draft_item.item_id, "purpose": draft.purpose,
            }, case_id=case.case_id)
        except Exception as e:
            audit.log_event(correlation_id, "hub", "draft_skipped",
                            {"reason": str(e)}, case_id=case.case_id)

        _persist_case(case, "executing")
        return HubResult(
            correlation_id=correlation_id, case_id=case.case_id,
            parsed_email=parsed, policy_evaluation=evaluation,
            enrichment=enrichment, email_context=email_context, work_items=work_items,
            case_status="executing",
            summary=f"Auto-approved; spawned {len(work_items)} work item(s).",
        )

    # human_review path
    # v2.22 — Skip the second Gemini call (reviewer.prepare_brief) in the
    # critical path. It was adding ~2-3s wait for content that's nice-to-have.
    # Use raw_summary as the headline; richer brief is generated on-demand
    # when the human review page is opened (or skipped entirely — the UI
    # already shows the parsed email, policy violations, enrichment, and
    # fulfilment plan, which together carry the operational content).
    from .schemas import ReviewBrief
    brief = ReviewBrief(
        headline=parsed.raw_summary,
        key_facts=[parsed.raw_summary],
        concerns=[v.message for v in evaluation.violations[:3]],
        suggested_action=(
            "approve" if evaluation.decision == "auto_approve"
            else ("reject" if evaluation.decision == "reject"
                  else "request_more_info")
        ),
        suggested_action_reason=(
            f"Policy decision: {evaluation.decision}. "
            f"{len(evaluation.violations)} violation(s), "
            f"{len(evaluation.matched_rules)} matched rule(s)."
        ),
    )

    # v2.17 — Build the fulfilment plan for sales-side cases. This drives
    # the SO Confirmation page UI: which lines are in stock, which need POs
    # raised (vendor-grouped), what the promised dispatch is, ship-in-full state.
    fulfilment_plan = None
    customer_info = None
    if parsed.intent in ("sales_order", "b2b_order", "retail_consumer_order"):
        try:
            from . import mock_sap as _ms
            cust_id = getattr(parsed, "customer_id", None)
            if cust_id:
                customer_info = _ms.lookup_customer(cust_id)
        except Exception:
            pass
        try:
            fulfilment_plan = build_fulfilment_plan(parsed, enrichment, customer=customer_info)
        except Exception as e:
            audit.log_event(correlation_id, "hub", "fulfilment_plan_failed",
                            {"error": str(e)}, case_id=case.case_id)

    human_payload = {
        "parsed_email": parsed.model_dump(mode="json"),
        "policy_evaluation": evaluation.model_dump(mode="json"),
        "enrichment": enrichment.model_dump(mode="json"),
        "email_context": email_context.model_dump(mode="json"),
        "brief": brief.model_dump(mode="json"),
    }
    if auto_created_so_id:
        human_payload["auto_created_so_id"] = auto_created_so_id
    if fulfilment_plan:
        human_payload["fulfilment_plan"] = fulfilment_plan

    human_item = _spawn_work_item(case.case_id, "human", "human.review", human_payload)
    work_items.append(human_item)
    audit.log_event(correlation_id, "hub", "spawned_human_review", {
        "item_id": human_item.item_id, "suggested_action": brief.suggested_action,
        "auto_created_so_id": auto_created_so_id,
    }, case_id=case.case_id)

    # v2.10 — pre-spawn pending SAP write items. v2.17: for sales-side intents
    # the SO already exists, so we skip the create_sales_order spawn. Instead,
    # we spawn purchase.create_po items per vendor group from the fulfilment plan.
    write_kind, write_payload = _build_sap_write_payload(parsed, enrichment)
    if write_kind == "sales.confirm_so":
        # v2.17 — SO was auto-created; spawn purchase creation per supplier group
        if fulfilment_plan and fulfilment_plan.get("supplier_grouped_pos"):
            for vendor_group in fulfilment_plan["supplier_grouped_pos"]:
                po_payload = {
                    "vendor_id": vendor_group["vendor_id"],
                    "vendor_name": vendor_group["vendor_name"],
                    "materials": vendor_group["lines"],
                    "reason": (f"Sales order {auto_created_so_id} has materials with no stock and "
                               f"no inbound PO from this vendor. Raise PO to fulfil."),
                    "linked_so_id": auto_created_so_id,
                }
                po_item = _spawn_work_item(case.case_id, "purchase", "purchase.create_po", po_payload)
                work_items.append(po_item)
                audit.log_event(correlation_id, "hub", "spawned_purchase_creation", {
                    "item_id": po_item.item_id, "vendor_id": vendor_group["vendor_id"],
                    "material_count": len(vendor_group["lines"]),
                    "linked_so_id": auto_created_so_id,
                }, case_id=case.case_id)
    elif write_kind:
        target_queue = "purchase" if write_kind in ("sap.write.create_pr", "purchase.create_po") else "sap"
        sap_item = _spawn_work_item(case.case_id, target_queue, write_kind, write_payload)
        work_items.append(sap_item)
        audit.log_event(correlation_id, "hub", "spawned_sap_pending_human_approval", {
            "item_id": sap_item.item_id, "kind": write_kind, "queue": target_queue,
            "linked_human_item": human_item.item_id,
        }, case_id=case.case_id)

    # v2.15 — supplier_amendment carries TWO changes (price + lead-time). The
    # primary write_kind above handles price; spawn a second pending SAP write
    # for the lead-time change.
    if (parsed.intent == "supplier_amendment"
            and parsed.proposed_new_lead_time_days is not None
            and parsed.proposed_new_lead_time_days > 0):
        material_id = parsed.referenced_material
        if not material_id and enrichment.materials:
            material_id = enrichment.materials[0].material_id
        if material_id:
            # Resolve current lead time so we can ADD to it
            current_lt = 21  # default if unknown
            try:
                m = mock_sap.lookup_material_by_id(material_id)
                if m and m.get("lead_time_days") is not None:
                    current_lt = int(m["lead_time_days"])
            except Exception:
                pass
            new_lt = current_lt + int(parsed.proposed_new_lead_time_days)
            lt_payload = {
                "material_id": material_id,
                "new_lead_time_days": new_lt,
                "delta_days": int(parsed.proposed_new_lead_time_days),
                "reason": f"Supplier amendment lead-time +{parsed.proposed_new_lead_time_days} days.",
            }
            lt_item = _spawn_work_item(case.case_id, "sap",
                                        "sap.write.update_material_lead_time", lt_payload)
            work_items.append(lt_item)
            audit.log_event(correlation_id, "hub", "spawned_sap_lead_time_pending",
                            {"item_id": lt_item.item_id, "material_id": material_id,
                             "new_lead_time_days": new_lt},
                            case_id=case.case_id)

    # v2.18 — acknowledge draft REMOVED. Only one email per case.

    # v2.18 — acknowledge draft REMOVED. Only one email per case. The single
    # confirmation/response draft is spawned at approval time
    # (_spawn_so_confirmation_from_plan, or auto_approve path's draft.confirm).

    _persist_case(case, "awaiting_human")
    return HubResult(
        correlation_id=correlation_id, case_id=case.case_id,
        parsed_email=parsed, policy_evaluation=evaluation,
        enrichment=enrichment, email_context=email_context, work_items=work_items,
        case_status="awaiting_human",
        summary=f"Routed to human review with {len(work_items)} work item(s).",
    )


# ---------- v2.8: Sales-side intake (KYC compliance) ----------

def process_sale(email_body: str) -> dict:
    """Sales-side intake. Customer wants to buy from us.

    Pipeline:
      1. Sales agent enriches (parse → resolve customer → KYC assessment)
      2. Hub examines KYC assessment:
         - If `blocks_sale=True`: route to compliance queue with required docs
         - If `tier == 'verified_large_transaction'`: route to human review (monitoring flag)
         - Otherwise: pass through, spawn an order acknowledgement
    """
    import uuid
    from .agents import sales_agent
    correlation_id = uuid.uuid4().hex[:12]
    case_id = uuid.uuid4().hex[:8]

    audit.log_event(correlation_id, "hub", "sales_intake_received",
                    {"preview": email_body[:160]}, case_id=case_id)

    enrichment = sales_agent.enrich(email_body, correlation_id, case_id)

    work_items: list[dict] = []
    case_status = "completed"
    decision = "allow"
    decision_reason = "Default — no compliance blocks."

    kyc_assess = enrichment.kyc_assessment or {}

    if kyc_assess.get("blocks_sale"):
        # Block the sale, spawn a compliance work item with required documents
        work_item = _spawn_work_item(
            case_id=case_id, queue="compliance", kind="compliance.kyc_required",
            payload={
                "intake_email": email_body,
                "customer": enrichment.customer or {
                    "customer_id": "(new)",
                    "name": "(new customer — not in master data)",
                },
                "items": enrichment.items,
                "total_value_aud": enrichment.total_value_aud,
                "kyc_assessment": kyc_assess,
                "required_documents": kyc_assess.get("required_documents", []),
            }
        )
        work_items.append(work_item)
        decision = "kyc_required"
        decision_reason = kyc_assess.get("reason", "KYC required.")
        case_status = "awaiting_compliance"
        audit.log_event(correlation_id, "policy_engine", "rule_fired", {
            "rule_id": "sales.kyc.required",
            "tier": kyc_assess.get("tier"),
            "blocks_sale": True,
        }, case_id=case_id)
    elif kyc_assess.get("tier") == "verified_large_transaction":
        # Verified customer but large transaction — flag for monitoring
        work_item = _spawn_work_item(
            case_id=case_id, queue="human", kind="human.review",
            payload={
                "intake_email": email_body,
                "customer": enrichment.customer,
                "items": enrichment.items,
                "total_value_aud": enrichment.total_value_aud,
                "monitoring_flag": True,
                "kyc_assessment": kyc_assess,
            }
        )
        work_items.append(work_item)
        decision = "flag_for_review"
        decision_reason = kyc_assess.get("reason", "Large transaction flag.")
        case_status = "awaiting_human"
        audit.log_event(correlation_id, "policy_engine", "rule_fired", {
            "rule_id": "sales.threshold.large_transaction",
            "tier": "verified_large_transaction",
            "blocks_sale": False,
        }, case_id=case_id)
    else:
        # Pass-through: consumer sale, or verified business under threshold
        audit.log_event(correlation_id, "policy_engine", "passed_through", {
            "tier": kyc_assess.get("tier", "none"),
            "reason": kyc_assess.get("reason", "No KYC required."),
        }, case_id=case_id)
        decision_reason = kyc_assess.get("reason", "Sale passes — no compliance blocks.")

    return {
        "correlation_id": correlation_id,
        "case_id": case_id,
        "decision": decision,
        "decision_reason": decision_reason,
        "enrichment": enrichment.to_dict(),
        "work_items": [{"item_id": w.item_id, "queue": w.queue, "kind": w.kind}
                       for w in work_items],
        "case_status": case_status,
    }


# ---------- Hub-managed work-item completion ----------

def execute_sap_work_item(item_id: str, approved_by: str | None = None) -> dict:
    """Hub triggers SAP write. Returns the SAP result dict.

    v2.16 — also accepts items from the `purchase` queue (PR/PO creation)
    which share the same SAP-write pipeline."""
    item = db.get_work_item(item_id)
    if not item:
        return {"ok": False, "error": "Work item not found"}
    if item["queue"] not in ("sap", "purchase"):
        return {"ok": False, "error": "Not a SAP-writeable work item"}
    if item["status"] != "pending":
        return {"ok": False, "error": f"Item already {item['status']}"}

    # Look up case to get correlation_id
    case = db.get_case(item["case_id"])
    correlation_id = case["correlation_id"] if case else "unknown"

    db.update_work_item(item_id, "in_progress", _now_iso())
    audit.log_event(correlation_id, "hub", "sap_work_item_executing",
                    {"item_id": item_id, "approved_by": approved_by},
                    case_id=item["case_id"])

    sap_result = sap_agent.execute_write(item["kind"], item["payload"],
                                          correlation_id, item["case_id"])
    new_status = "completed" if sap_result.success else "failed"
    db.update_work_item(item_id, new_status, _now_iso(),
                        result=sap_result.model_dump(mode="json"))

    # Build a SAP-side deep-link so the audit entry includes a clickable
    # "see this change in SAP" URL with the hub case_id back-reference.
    sap_deep_link = None
    if new_status == "completed" and item["kind"] == "sap.write.update_po_date":
        po_id = (item.get("payload") or {}).get("po_id")
        if po_id:
            sap_deep_link = (
                f"http://localhost:8001/app/transaction/ME23N"
                f"?po_id={po_id}"
                f"&hub_case_id={item['case_id']}"
            )
    elif new_status == "completed" and item["kind"] == "sap.write.update_material_price":
        material_id = (item.get("payload") or {}).get("material_id")
        if material_id:
            sap_deep_link = (
                f"http://localhost:8001/app/transaction/MD04"
                f"?material_id={material_id}"
                f"&hub_case_id={item['case_id']}"
            )
    elif new_status == "completed" and item["kind"] == "sap.write.create_sales_order":
        # v2.15 — deep-link to VA03 with the just-created SO + spawn order
        # confirmation draft populated with the SO details.
        so_id = sap_result.sap_document_id
        if so_id:
            sap_deep_link = (
                f"http://localhost:8001/app/transaction/VA03"
                f"?so_id={so_id}"
                f"&hub_case_id={item['case_id']}"
            )
            try:
                _spawn_order_confirmation_draft(item, sap_result, correlation_id)
            except Exception as e:
                audit.log_event(correlation_id, "hub",
                                "order_confirmation_draft_failed",
                                {"error": str(e)}, case_id=item["case_id"])
    elif new_status == "completed" and item["kind"] in ("sap.write.create_pr", "purchase.create_po"):
        # v2.16 — after PR/PO created, spawn supplier-email draft sourced
        # from the SAP doc (or payload as fallback).
        doc_id = sap_result.sap_document_id
        if doc_id:
            # Deep-link to ME23N if it's a PO
            if doc_id.startswith("PO"):
                sap_deep_link = (
                    f"http://localhost:8001/app/transaction/ME23N"
                    f"?po_id={doc_id}"
                    f"&hub_case_id={item['case_id']}"
                )
            try:
                _spawn_pr_supplier_draft(item, sap_result, correlation_id)
            except Exception as e:
                audit.log_event(correlation_id, "hub",
                                "supplier_po_draft_failed",
                                {"error": str(e)}, case_id=item["case_id"])
    elif new_status == "completed" and item["kind"] == "sap.write.update_po_line_amendment":
        # v2.24 — Final write of the supplier amendment trio (price + lead time
        # + PO line patch). Spawn the supplier response email referencing the
        # updated PO. Deep-link to ME23N for the patched PO.
        po_id = (item.get("payload") or {}).get("po_id")
        if po_id:
            sap_deep_link = (
                f"http://localhost:8001/app/transaction/ME23N"
                f"?po_id={po_id}"
                f"&hub_case_id={item['case_id']}"
            )
        try:
            _spawn_supplier_amendment_response_draft(item, sap_result, correlation_id)
        except Exception as e:
            audit.log_event(correlation_id, "hub",
                            "supplier_amendment_draft_failed",
                            {"error": str(e)}, case_id=item["case_id"])

    audit_payload = {
        "item_id": item_id, "status": new_status,
        "sap_document_id": sap_result.sap_document_id,
    }
    if sap_deep_link:
        audit_payload["sap_deep_link"] = sap_deep_link

    audit.log_event(correlation_id, "hub", "sap_work_item_done", audit_payload,
                    case_id=item["case_id"])
    return {"ok": True, "status": new_status,
            "sap_result": sap_result.model_dump(mode="json"),
            "sap_deep_link": sap_deep_link}


def send_email_draft(item_id: str, body: str | None = None,
                     subject: str | None = None) -> dict:
    """Mark a draft as sent. (Mock: doesn't actually send anything.)"""
    item = db.get_work_item(item_id)
    if not item:
        return {"ok": False, "error": "Work item not found"}
    if item["queue"] != "email_draft":
        return {"ok": False, "error": "Not an email draft"}
    if item["status"] != "pending":
        return {"ok": False, "error": f"Item already {item['status']}"}

    case = db.get_case(item["case_id"])
    correlation_id = case["correlation_id"] if case else "unknown"

    # Allow human edits to override the drafted body/subject
    drafted = item["payload"].get("drafted_email", {})
    if body is not None:
        drafted["body"] = body
    if subject is not None:
        drafted["subject"] = subject

    db.update_work_item(item_id, "completed", _now_iso(),
                        result={"sent_at": _now_iso(),
                                "final_subject": drafted.get("subject"),
                                "final_body": drafted.get("body"),
                                "to": drafted.get("to")})
    audit.log_event(correlation_id, "email_draft_agent",
                    "draft_sent_by_human", {
                        "item_id": item_id,
                        "to": drafted.get("to"),
                        "subject": drafted.get("subject"),
                    }, case_id=item["case_id"])
    return {"ok": True, "to": drafted.get("to"),
            "subject": drafted.get("subject")}


def decide_human_review(item_id: str, decision: str,
                         note: str = "") -> dict:
    """Human reviewer makes a decision on a human-queue item.

    v2.10 enhancement — if decision is 'approved' AND there's a linked
    sap.write.* item on the same case, fire the SAP write immediately as
    part of the same approval click. The reviewer no longer needs a second
    trip to the SAP Queue.
    """
    item = db.get_work_item(item_id)
    if not item:
        return {"ok": False, "error": "Work item not found"}
    if item["queue"] != "human":
        return {"ok": False, "error": "Not a human-review item"}
    if decision not in ("approved", "rejected", "info_requested"):
        return {"ok": False, "error": "Invalid decision"}

    case = db.get_case(item["case_id"])
    correlation_id = case["correlation_id"] if case else "unknown"

    db.update_work_item(item_id, "completed", _now_iso(),
                        result={"decision": decision,
                                "note": note, "decided_at": _now_iso()},
                        note=note)
    audit.log_event(correlation_id, "reviewer_human", "decision_made",
                    {"item_id": item_id, "decision": decision, "note": note},
                    case_id=item["case_id"])

    result: dict = {"ok": True, "decision": decision}

    # If approved, chain through to any pending SAP write on the same case
    if decision == "approved":
        # v2.17 — sales-side cases: SO is already created. Spawn the customer
        # confirmation email draft using the SAP doc + fulfilment plan.
        payload = item.get("payload") or {}
        auto_so_id = payload.get("auto_created_so_id")
        fulfil = payload.get("fulfilment_plan")
        if auto_so_id:
            try:
                _spawn_so_confirmation_from_plan(item, auto_so_id, fulfil, correlation_id)
                result["spawned_customer_confirmation"] = True
            except Exception as e:
                audit.log_event(correlation_id, "hub", "so_confirmation_failed",
                                {"error": str(e)}, case_id=item["case_id"])

        sap_items = db.list_work_items(case_id=item["case_id"],
                                        queue="sap", status="pending")
        # v2.24 — Order matters for supplier_amendment: PO-line amendment must
        # run LAST so its post-execute hook spawns the supplier draft after the
        # material master has been updated.
        def _write_order_key(w):
            order = {
                "sap.write.update_material_price": 0,
                "sap.write.update_material_lead_time": 1,
                "sap.write.update_po_line_amendment": 99,  # last
            }
            return order.get(w["kind"], 50)
        sap_items.sort(key=_write_order_key)

        for sap_item in sap_items:
            audit.log_event(correlation_id, "hub", "chained_sap_execute",
                            {"trigger": "human_approve",
                             "sap_item_id": sap_item["item_id"],
                             "sap_kind": sap_item["kind"]},
                            case_id=item["case_id"])
            try:
                sap_result = execute_sap_work_item(sap_item["item_id"],
                                                    approved_by="human-review-chain")
                result.setdefault("sap_executions", []).append({
                    "item_id": sap_item["item_id"],
                    "kind": sap_item["kind"],
                    "result": sap_result,
                })
            except Exception as e:
                result.setdefault("sap_executions", []).append({
                    "item_id": sap_item["item_id"],
                    "kind": sap_item["kind"],
                    "error": str(e)[:200],
                })

        # v2.24 — After chained writes, if a supplier amendment draft was
        # spawned, redirect there. Otherwise existing logic in api_human_decide
        # finds any pending draft.
        drafts = db.list_work_items(case_id=item["case_id"],
                                     queue="email_draft", status="pending")
        amend_drafts = [d for d in drafts
                         if d.get("kind") == "email.supplier_amendment_response"]
        if amend_drafts:
            result["redirect_url"] = f"/queue/email/{amend_drafts[-1]['item_id']}"

    return result


def _spawn_so_confirmation_from_plan(human_item: dict, so_id: str,
                                      fulfil: dict | None, correlation_id: str) -> None:
    """v2.18 — Customer confirmation email built from the auto-created SO +
    fulfilment plan. Drops supplier names from customer-facing copy. Uses
    single ETA date stamp. When ship-in-full + back-orders exist, in-stock
    lines show 'In stock — pending back-ordered material'."""
    from . import mock_sap
    payload = human_item.get("payload") or {}
    parsed = payload.get("parsed_email") or {}
    case_id = human_item["case_id"]
    cust_name = parsed.get("customer_name") or parsed.get("requester", {}).get("name") or "Customer"
    cust_email = parsed.get("customer_email") or parsed.get("requester", {}).get("email") or ""
    cust_po_ref = parsed.get("customer_po_reference") or "—"

    sap_doc = None
    try:
        sap_doc = mock_sap.lookup_sales_order(so_id)
    except Exception:
        sap_doc = None

    total_value = (sap_doc or {}).get("total_value", "")
    currency = (sap_doc or {}).get("currency", "AUD")
    promised = (fulfil or {}).get("promised_dispatch_date") \
               or (sap_doc or {}).get("promised_dispatch_date", "")

    ship_in_full = (fulfil or {}).get("ship_in_full", True)
    order_status = (fulfil or {}).get("order_status", "ready_to_ship")
    lines = (fulfil or {}).get("lines", [])

    # Find back-ordered lines (used to annotate in-stock lines under ship-in-full)
    back_ordered_lines = [ln for ln in lines if ln.get("status") in ("needs_new_po", "waiting_on_inbound_po")]
    in_stock_lines = [ln for ln in lines if ln.get("status") == "in_stock"]

    # Compose body
    if order_status == "ready_to_ship":
        intro = (
            "Thank you for your order. All items are in stock and your order "
            "has been released to our warehouse for dispatch within 48 hours.\n"
        )
    elif ship_in_full and back_ordered_lines:
        intro = (
            "Thank you for your order. As your order is being shipped in full, "
            f"the entire shipment will dispatch once all materials are available. "
            f"ETA {promised}.\n"
        )
    else:
        intro = (
            "Thank you for your order. Some items are in stock and ready for "
            "dispatch; others are pending. Details below.\n"
        )

    # v2.23 — Restructure line items into explicit groups so the customer can
    # see at a glance how many items are ready vs being sourced. Previous copy
    # buried this; reading the email was ambiguous about how much we acknowledged.
    ready_lines = []
    backorder_lines = []
    for ln in lines:
        desc = ln.get("description", "")
        qty = ln.get("qty_ordered", 0)
        mid = ln.get("material_id", "")
        status = ln.get("status")
        if status == "in_stock":
            ready_lines.append(f"    {qty:>3} × {desc} ({mid})")
        else:
            eta = ln.get("promised_date", "TBC")
            backorder_lines.append(f"    {qty:>3} × {desc} ({mid})  — ETA {eta}")

    sections = []
    if ready_lines:
        sections.append(
            f"Ready to ship ({len(ready_lines)} item{'s' if len(ready_lines) != 1 else ''}):\n"
            + "\n".join(ready_lines)
        )
    if backorder_lines:
        sections.append(
            f"Being sourced ({len(backorder_lines)} item{'s' if len(backorder_lines) != 1 else ''}):\n"
            + "\n".join(backorder_lines)
        )
    lines_block = "\n\n".join(sections) if sections else "  (no line items)"

    # If ship-in-full + back-orders exist, add an explicit holding note so the
    # customer understands their in-stock items aren't sitting in limbo —
    # they're physically ready, just held by ship-in-full policy.
    hold_note = ""
    if ship_in_full and ready_lines and backorder_lines:
        hold_note = (
            f"\nNote: your {len(ready_lines)} ready item{'s are' if len(ready_lines) != 1 else ' is'} "
            f"reserved against this sales order and will dispatch with the back-ordered "
            f"item{'s' if len(backorder_lines) != 1 else ''} once available, per your "
            f"ship-in-full requirement.\n"
        )

    # v2.19 — Did we silently align pricing? Detect by comparing parsed prices
    # to SAP published price. If a quote_reference is on the email, we
    # honour the customer's quoted price and don't mention pricing.
    quote_ref = parsed.get("quote_reference")
    pricing_aligned = False
    if not quote_ref:
        try:
            for it in parsed.get("items") or []:
                mid = it.get("material_id")
                if not mid:
                    continue
                quoted = float(it.get("unit_price") or 0)
                sap_m = mock_sap.lookup_material_by_id(mid)
                if not sap_m:
                    continue
                contract = float(sap_m.get("list_price") or 0)
                if contract <= 0 or quoted <= 0:
                    continue
                if abs(quoted - contract) / contract >= 0.01:
                    pricing_aligned = True
                    break
        except Exception:
            pass

    pricing_note = ""
    if pricing_aligned:
        pricing_note = (
            "\nPlease note: pricing on this order has been aligned with our "
            "current published rates. Your sales order reflects the correct totals.\n"
        )

    # v2.25 — Include a clickable link to VA03 so the customer can view the
    # authoritative sales order in SAP. Mirrors the ME23N deep-link in the
    # supplier PO email — keeps the round-trip "email references real SAP doc"
    # story consistent across customer- and supplier-facing communications.
    sap_link_line = ""
    if so_id:
        sap_link_line = (
            f"\nYou can view this sales order in SAP at:\n"
            f"  http://localhost:8001/app/transaction/VA03?so_id={so_id}\n"
        )

    body = (
        f"Dear {cust_name},\n\n"
        f"{intro}\n"
        f"Sales Order: {so_id}\n"
        f"Customer PO Reference: {cust_po_ref}\n"
        f"Total value: ${total_value} {currency}\n"
        f"ETA: {promised}\n\n"
        f"{lines_block}\n"
        f"{hold_note}"
        f"{pricing_note}"
        f"{sap_link_line}"
        f"\nIf you have any questions, please reply to this email.\n\n"
        f"Kind regards,\nFanco Sales Team\n"
    )

    subject = f"Order confirmation — {so_id}"

    # v2.25 — generate the SO 'attachment' alongside the customer confirmation
    # email, mirroring the supplier-PO attachment pattern.
    attachments = []
    if sap_doc:
        att = _write_so_attachment_html(sap_doc, so_id, fulfil)
        if att:
            attachments = [{"url": att[0], "filename": att[1], "label": f"SO {so_id} (HTML)"}]

    _spawn_work_item(case_id=case_id, queue="email_draft",
                     kind="email.order_confirmation",
                     payload={
                         "kind": "order_confirmation",
                         "to": cust_email,
                         "subject": subject,
                         "body": body,
                         "case_id": case_id,
                         "sap_document_id": so_id,
                         "auto_generated_from_sap_doc": bool(sap_doc),
                         "attachments": attachments,
                     })
    audit.log_event(correlation_id, "hub", "so_confirmation_draft_spawned",
                    {"so_id": so_id, "case_id": case_id,
                     "order_status": order_status,
                     "attachment": bool(attachments)},
                    case_id=case_id)


# ---------- Helpers ----------

def _build_sap_write_payload(parsed: ParsedEmail,
                              enrichment: SAPEnrichment) -> tuple[str | None, dict]:
    """Decide which SAP write the auto-approved decision implies, and build payload."""
    if parsed.intent == "po_delay" and parsed.referenced_po and parsed.proposed_new_date:
        # Apply to ALL lines of the referenced PO (a delay notice from the
        # supplier typically affects every line on the same PO).
        line_nos: list[int] = []
        if enrichment.purchase_orders:
            po = enrichment.purchase_orders[0]
            line_nos = [li["line_no"] for li in po.line_items]
        if not line_nos:
            line_nos = [10]
        return ("sap.write.update_po_date", {
            "po_id": parsed.referenced_po,
            "line_nos": line_nos,
            "new_date": str(parsed.proposed_new_date),
            "reason": f"Supplier-notified delay; auto-approved within tolerance. "
                      f"Original email: {parsed.raw_summary[:60]}",
        })

    if parsed.intent == "price_update" and parsed.proposed_new_price:
        # Resolve which material — referenced_material from the email, else
        # the first SAP-enriched material match, else the first item description.
        material_id = parsed.referenced_material
        if not material_id and enrichment.materials:
            material_id = enrichment.materials[0].material_id
        if not material_id and parsed.items:
            # Try description-based resolution as a last resort
            material_id = parsed.items[0].description
        from datetime import date
        return ("sap.write.update_material_price", {
            "material_id": material_id,
            "new_price": str(parsed.proposed_new_price),
            "currency": parsed.currency or "AUD",
            "valid_from": str(date.today()),
            "reason": f"Supplier-initiated price change; reviewer-approved. "
                      f"Original email: {parsed.raw_summary[:60]}",
        })

    if parsed.intent == "supplier_amendment" and parsed.proposed_new_price:
        # Treat the same as price_update for the primary write; lead-time write
        # is spawned separately by the orchestrator.
        material_id = parsed.referenced_material
        if not material_id and enrichment.materials:
            material_id = enrichment.materials[0].material_id
        if not material_id and parsed.items:
            material_id = parsed.items[0].description
        from datetime import date
        return ("sap.write.update_material_price", {
            "material_id": material_id,
            "new_price": str(parsed.proposed_new_price),
            "currency": parsed.currency or "AUD",
            "valid_from": str(date.today()),
            "reason": f"Supplier amendment (price + lead-time). "
                      f"Original email: {parsed.raw_summary[:60]}",
        })

    if parsed.intent == "procurement_request":
        return ("sap.write.create_pr", _build_pr_payload(parsed))

    # v2.15 — sales-side intents that the unified pipeline routes here too
    if parsed.intent in ("sales_order", "b2b_order", "retail_consumer_order"):
        # v2.17 — SO is auto-created BEFORE this function runs. So instead of
        # spawning a create_sales_order write, we spawn a sales.confirm_so
        # work item that lets the human verify stock + pricing + fulfilment
        # plan, then confirm.
        return ("sales.confirm_so", _build_sales_order_payload(parsed))

    return (None, {})


def _auto_create_sales_order(parsed: "ParsedEmail", enrichment, correlation_id: str, case_id: str) -> str | None:
    """v2.17 — Agent auto-creates the SO in SAP immediately for sales-side
    intents. Returns the SAP-assigned SO id, or None on failure.

    Architectural rationale: B2B/retail customers ordering online have already
    seen our pricing + lead times. We honour the order they placed by issuing
    the SO immediately, then verify/fulfil it in the hub."""
    from . import mock_sap
    payload = _build_sales_order_payload(parsed)
    # Convert qty types for SAP service
    for it in payload.get("items", []):
        try:
            it["quantity"] = int(it.get("quantity") or 0)
        except (TypeError, ValueError):
            it["quantity"] = 0
    result = mock_sap.create_sales_order(
        customer_id=payload.get("customer_id", ""),
        customer_name=payload.get("customer_name", ""),
        items=payload.get("items", []),
        correlation_id=correlation_id,
        requested_delivery_date=payload.get("requested_delivery_date", ""),
        promised_dispatch_date=payload.get("promised_dispatch_date", ""),
        customer_po_reference=payload.get("customer_po_reference", ""),
        notes=payload.get("notes", ""),
    )
    if result and result.get("success"):
        return result.get("document_id")
    return None


def build_fulfilment_plan(parsed: "ParsedEmail", enrichment, customer: dict | None = None) -> dict:
    """v2.17 — Inspect each line on a sales order against stock + inbound POs,
    decide what's confirmed, what needs back-order, what needs PO raised.

    Honours ship-in-full: if customer is ship-in-full and ANY line is short,
    the WHOLE order waits until all lines are available.
    """
    from datetime import date, timedelta
    from . import mock_sap

    ship_in_full = bool(customer and customer.get("ship_in_full"))
    today = date.today()
    plan_lines = []
    materials_needing_po: dict[str, list[dict]] = {}

    mat_by_id = {m.material_id: m for m in (enrichment.materials or [])}

    # Bulk-fetch stock + open POs once; index by material_id for fast per-line lookup
    try:
        stock_blob = mock_sap.bulk_fetch_stock_and_sales(days_back=90)
        stock_rows = stock_blob.get("stock", []) or []
    except Exception:
        stock_rows = []
    try:
        open_pos_blob = mock_sap.bulk_fetch_open_pos()
        open_pos = open_pos_blob.get("purchase_orders", []) or []
    except Exception:
        open_pos = []

    # Index stock per material
    stock_by_material: dict[str, int] = {}
    for s in stock_rows:
        m_id = s.get("material_id") or s.get("material")
        if not m_id:
            continue
        stock_by_material[m_id] = stock_by_material.get(m_id, 0) + int(s.get("unrestricted_qty", 0) or 0)

    # Index inbound POs per material
    inbound_po_by_material: dict[str, dict] = {}
    for po in open_pos:
        m_id = po.get("material_id") or po.get("material")
        if not m_id or m_id in inbound_po_by_material:
            continue
        inbound_po_by_material[m_id] = {
            "po_id": po.get("po_id") or po.get("document_id"),
            "expected_delivery_date": po.get("delivery_date") or po.get("expected_delivery_date"),
        }

    promised_dispatch = today + timedelta(days=2)

    for it in parsed.items:
        mid = getattr(it, "material_id", "") or ""
        qty_ordered = int(it.quantity or 0)
        m_enrichment = mat_by_id.get(mid) if mid else None

        available = stock_by_material.get(mid, 0)
        inbound = inbound_po_by_material.get(mid)
        inbound_po_id = inbound["po_id"] if inbound else None
        inbound_po_eta = inbound["expected_delivery_date"] if inbound else None

        lead_time = 21
        vendor_id = None
        vendor_name = None
        material_desc = (m_enrichment.description if m_enrichment else it.description) or "(unknown)"

        if mid:
            try:
                sap_m = mock_sap.lookup_material_by_id(mid)
                if sap_m:
                    if sap_m.get("lead_time_days"):
                        lead_time = int(sap_m["lead_time_days"])
                    vendor_id = (sap_m.get("preferred_vendor_id")
                                 or sap_m.get("primary_vendor_id")
                                 or sap_m.get("vendor_id"))
                    if vendor_id:
                        try:
                            v = mock_sap.lookup_vendor(vendor_id)
                            if v:
                                vendor_name = v.get("name") or vendor_id
                        except Exception:
                            vendor_name = vendor_id
                    if not material_desc or material_desc == "(unknown)":
                        material_desc = sap_m.get("description", material_desc)
            except Exception:
                pass

        line = {
            "material_id": mid,
            "description": material_desc,
            "qty_ordered": qty_ordered,
            "qty_available": available,
        }

        if available >= qty_ordered:
            line["status"] = "in_stock"
            line["promised_date"] = str(promised_dispatch)
        elif inbound_po_id and inbound_po_eta:
            line["status"] = "waiting_on_inbound_po"
            line["inbound_po_id"] = inbound_po_id
            line["inbound_po_eta"] = inbound_po_eta
            try:
                eta_date = date.fromisoformat(inbound_po_eta[:10])
                line["promised_date"] = str(eta_date + timedelta(days=2))
            except Exception:
                line["promised_date"] = "(pending PO arrival)"
        else:
            vendor_id = vendor_id or "UNKNOWN"
            vendor_name = vendor_name or vendor_id
            promised_for_line = today + timedelta(days=lead_time + 2)
            # v2.25 — apply MOQ rounding: order at least MOQ even if customer need is lower
            moq = _moq_for(mid)
            qty_to_order = max(int(qty_ordered or 0), moq)
            moq_applied = qty_to_order > int(qty_ordered or 0)
            line["status"] = "needs_new_po"
            line["supplier_for_new_po"] = vendor_id
            line["supplier_name_for_new_po"] = vendor_name
            line["expected_lead_time_days"] = lead_time
            line["promised_date"] = str(promised_for_line)
            line["moq"] = moq
            line["qty_to_order"] = qty_to_order
            line["moq_applied"] = moq_applied
            materials_needing_po.setdefault(vendor_id, []).append({
                "material_id": mid,
                "description": line["description"],
                "quantity": qty_to_order,
                "qty_customer_need": int(qty_ordered or 0),
                "moq": moq,
                "moq_applied": moq_applied,
                "vendor_name": vendor_name,
            })

        plan_lines.append(line)

    supplier_grouped_pos = [
        {
            "vendor_id": vid,
            "vendor_name": lines[0]["vendor_name"] if lines else vid,
            "lines": lines,
        }
        for vid, lines in materials_needing_po.items()
    ]

    statuses = {ln["status"] for ln in plan_lines}
    if statuses == {"in_stock"}:
        order_status = "ready_to_ship"
        final_dispatch = str(promised_dispatch)
    elif ship_in_full:
        order_status = "waiting_on_po"
        latest = max(
            (ln.get("promised_date", "") for ln in plan_lines if ln.get("promised_date", "").startswith("20")),
            default=str(promised_dispatch),
        )
        final_dispatch = latest
        for ln in plan_lines:
            ln["promised_date"] = final_dispatch
    else:
        order_status = "partial_shipping"
        final_dispatch = str(promised_dispatch)

    return {
        "ship_in_full": ship_in_full,
        "lines": plan_lines,
        "supplier_grouped_pos": supplier_grouped_pos,
        "order_status": order_status,
        "promised_dispatch_date": final_dispatch,
    }


def _build_sales_order_payload(parsed: "ParsedEmail") -> dict:
    """v2.15 — build a sales-order write payload from parsed customer email."""
    from datetime import date, timedelta
    requested = (parsed.needed_by or (date.today() + timedelta(days=14)))
    promised = requested  # default; back-order path may override later
    items = []
    for it in parsed.items:
        items.append({
            "material_id": getattr(it, "material_id", "") or "",
            "description": it.description,
            "quantity": it.quantity,
            "unit_price": str(it.unit_price),
            "currency": parsed.currency or "AUD",
        })
    customer_id = getattr(parsed, "customer_id", "") or ""
    customer_name = getattr(parsed, "customer_name", "") or ""
    return {
        "customer_id": customer_id or "UNKNOWN",
        "customer_name": customer_name,
        "items": items,
        "requested_delivery_date": str(requested),
        "promised_dispatch_date": str(promised),
        "customer_po_reference": getattr(parsed, "customer_po_reference", "") or "",
        "notes": (parsed.raw_summary or "")[:200],
    }


def _build_pr_payload(parsed: ParsedEmail) -> dict:
    from datetime import date, timedelta
    delivery = (parsed.needed_by or (date.today() + timedelta(days=14)))
    return {
        "document_type": "NB",
        "requester_id": parsed.requester.email.split("@")[0],
        "cost_center": parsed.cost_center,
        "items": [
            {
                "material_text": item.description[:40],
                "quantity": item.quantity,
                "unit": "EA",
                "net_price": str(item.unit_price),
                "currency": parsed.currency,
                "vendor_id": item.vendor_id,
                "delivery_date": str(delivery),
            }
            for item in parsed.items
        ],
        "header_note": (parsed.justification or
                        "Auto-generated procurement request")[:100],
    }


def _spawn_order_confirmation_draft(sap_item: dict, sap_result, correlation_id: str) -> None:
    """v2.15/v2.16 — after a SO is created in SAP, fetch the just-created SO
    document back from SAP and build the confirmation email from THAT (not
    from the hub's pre-flight payload). This ensures whatever SAP assigned
    (real SO number, line numbers, promised dates, line totals) is what the
    customer sees in the email."""
    so_id = sap_result.sap_document_id
    payload = sap_item.get("payload") or {}
    case_id = sap_item["case_id"]

    # v2.16 — re-read the SAP document so the draft is built from the source of truth
    sap_doc = None
    try:
        sap_doc = mock_sap.lookup_sales_order(so_id)
    except Exception:
        sap_doc = None

    if sap_doc:
        cust_name = sap_doc.get("customer_name") or payload.get("customer_name", "Customer")
        items = sap_doc.get("line_items", []) or []
        promised = sap_doc.get("promised_dispatch_date") or ""
        total_value = sap_doc.get("total_value", "")
        currency = sap_doc.get("currency", "AUD")
        cust_po_ref = sap_doc.get("customer_po_reference") or payload.get("customer_po_reference", "—")
    else:
        # Fallback to payload if SAP doc unavailable
        cust_name = payload.get("customer_name") or payload.get("customer_id", "Customer")
        items = payload.get("items", []) or []
        promised = (sap_result.raw_response or {}).get("promised_dispatch_date") \
                   or payload.get("promised_dispatch_date", "")
        total_value = (sap_result.raw_response or {}).get("total_value", "")
        currency = (sap_result.raw_response or {}).get("currency", "AUD")
        cust_po_ref = payload.get("customer_po_reference", "—")

    # Build a clean plain-text body with the *SAP-assigned* line items
    lines = []
    for it in items:
        desc = it.get("description") or it.get("material_id", "item")
        qty = it.get("quantity", 0)
        price = it.get("unit_price", "0")
        line_no = it.get("line_no", "—")
        line_total = it.get("line_total", "")
        line_total_str = f"${line_total}" if line_total else f"${(int(qty or 0) * float(price or 0)):.2f}"
        lines.append(f"  Line {line_no:>4}  |  {qty} x {desc[:36]:<36}  @ ${price} ea = {line_total_str}")
    lines_text = "\n".join(lines) if lines else "  (no line items)"

    has_back_order = any(it.get("back_order") for it in items)
    back_order_note = ""
    if has_back_order:
        back_order_note = (
            f"\n\nPlease note: some items are currently being replenished. "
            f"ETA {promised} based on our inbound supply schedule.\n"
        )

    body = (
        f"Dear {cust_name},\n\n"
        f"Thank you for your order. This email confirms your sales order has been "
        f"created in our system.\n\n"
        f"Sales Order: {so_id}\n"
        f"Customer PO Reference: {cust_po_ref}\n"
        f"ETA: {promised}\n"
        f"Total value: ${total_value} {currency}\n\n"
        f"Line items:\n{lines_text}\n"
        f"{back_order_note}"
        f"\nIf you have any questions, please reply to this email.\n\n"
        f"Kind regards,\n"
        f"Fanco Sales Team\n"
    )

    subject = f"Order confirmation — {so_id}"

    draft_payload = {
        "kind": "order_confirmation",
        "to": payload.get("customer_email") or "",
        "subject": subject,
        "body": body,
        "case_id": case_id,
        "sap_document_id": so_id,
        "customer_id": payload.get("customer_id"),
        "auto_generated_from_sap_doc": bool(sap_doc),
    }
    _spawn_work_item(case_id=case_id, queue="email_draft",
                     kind="email.order_confirmation", payload=draft_payload)
    audit.log_event(correlation_id, "hub", "order_confirmation_draft_spawned",
                    {"so_id": so_id, "case_id": case_id,
                     "source": "sap_doc" if sap_doc else "payload_fallback"},
                    case_id=case_id)


def _spawn_supplier_amendment_response_draft(sap_item: dict, sap_result, correlation_id: str) -> None:
    """v2.24 — After the PO-line amendment write completes, draft an email to
    the supplier acknowledging the change. Re-fetches the patched PO from SAP
    so the email shows the updated line items."""
    payload = sap_item.get("payload") or {}
    po_id = payload.get("po_id")
    case_id = sap_item["case_id"]
    if not po_id:
        return

    # Re-fetch the updated PO so the email reflects authoritative SAP state
    po_doc = None
    try:
        po_doc = mock_sap.lookup_purchase_order(po_id)
    except Exception:
        po_doc = None

    vendor_name = ""
    vendor_id = ""
    supplier_email = ""
    if po_doc:
        vendor_id = po_doc.get("vendor_id") or po_doc.get("supplier_id", "")
        vendor_name = po_doc.get("vendor_name") or po_doc.get("supplier_name", "") or vendor_id
        # Try to resolve vendor email
        try:
            v = mock_sap.lookup_vendor(vendor_id)
            if v:
                supplier_email = v.get("email") or v.get("contact_email") or ""
                vendor_name = vendor_name or v.get("name", "")
        except Exception:
            pass

    # Look up the case to recover the parsed-email context (old price, etc.)
    case = db.get_case(case_id)
    parsed = (case.get("parsed_email") or {}) if case else {}
    proposed_new_price = parsed.get("proposed_new_price")
    proposed_new_lead_time_days = parsed.get("proposed_new_lead_time_days")

    # Build updated-line block
    lines = []
    amended_old_price = None
    amended_new_price = payload.get("new_unit_price")
    amended_new_date = payload.get("new_delivery_date")
    amended_material = payload.get("material_id")

    if po_doc and po_doc.get("line_items"):
        for ln in po_doc.get("line_items", []):
            line_no = ln.get("line_no", "—")
            desc = ln.get("description") or ln.get("material_id") or "item"
            qty = ln.get("quantity", 0)
            price = ln.get("unit_price", "0")
            delivery = ln.get("delivery_date", "")
            lines.append(f"    Line {line_no:>3}  |  {qty} × {desc[:38]:<38}  @ ${price}  delivery {delivery}")

    lines_text = "\n".join(lines) if lines else "  (no line items)"

    # Compose body
    price_clause = ""
    if amended_new_price:
        price_clause = f"unit price updated to ${amended_new_price}"
    delivery_clause = ""
    if amended_new_date:
        delivery_clause = f"revised delivery date of {amended_new_date}"

    change_summary = " and ".join(c for c in [price_clause, delivery_clause] if c)

    body = (
        f"Dear {vendor_name or 'Supplier'},\n\n"
        f"Thank you for confirming the amendment to {po_id}. We've updated our "
        f"records accordingly — please find the revised line below for your reference.\n\n"
        f"Purchase Order: {po_id}\n"
        f"Vendor: {vendor_name} ({vendor_id})\n"
        f"Change: {change_summary or 'see line item below'}\n\n"
        f"Updated line items:\n{lines_text}\n\n"
        f"Please consider this our acceptance of the amendment. Reply to this email "
        f"if anything does not match your records.\n\n"
        f"Kind regards,\n"
        f"Fanco Procurement Team\n"
    )

    subject = f"Updated PO {po_id} — amendment acknowledged"

    _spawn_work_item(
        case_id=case_id,
        queue="email_draft",
        kind="email.supplier_amendment_response",
        payload={
            "kind": "supplier_amendment_response",
            "to": supplier_email,
            "subject": subject,
            "body": body,
            "case_id": case_id,
            "sap_document_id": po_id,
            "vendor_id": vendor_id,
            "auto_generated_from_sap_doc": bool(po_doc),
        },
    )
    audit.log_event(correlation_id, "hub", "supplier_amendment_draft_spawned",
                    {"po_id": po_id, "vendor_id": vendor_id,
                     "amended_material": amended_material,
                     "new_price": amended_new_price,
                     "new_delivery_date": amended_new_date},
                    case_id=case_id)


def _spawn_pr_supplier_draft(sap_item: dict, sap_result, correlation_id: str) -> None:
    """v2.16/v2.20 — After PR/PO created, fetch doc back from SAP and build
    supplier email from authoritative SAP data. Handles both PR (items[])
    and PO (materials[]) payload shapes."""
    doc_id = sap_result.sap_document_id
    payload = sap_item.get("payload") or {}
    case_id = sap_item["case_id"]
    is_po = doc_id and doc_id.startswith("PO")
    doc_label = "Purchase Order" if is_po else "Purchase Requisition"

    # Fetch the just-created PO from SAP (authoritative source)
    sap_doc = None
    try:
        if is_po:
            sap_doc = mock_sap.lookup_purchase_order(doc_id)
    except Exception:
        sap_doc = None

    # Resolve vendor from SAP doc OR from work item payload
    vendor_id = ""
    vendor_name = ""
    if sap_doc:
        vendor_id = sap_doc.get("vendor_id", "") or ""
        vendor_name = sap_doc.get("vendor_name", "") or ""
    if not vendor_id:
        vendor_id = payload.get("vendor_id", "") or ""
        vendor_name = payload.get("vendor_name", "") or vendor_id
    if vendor_id and not vendor_name:
        try:
            v = mock_sap.lookup_vendor(vendor_id)
            if v:
                vendor_name = v.get("name", vendor_id)
        except Exception:
            vendor_name = vendor_id

    # Build line entries — prefer the SAP doc line_items (real data), else
    # fall back to the work item payload.
    lines = []
    expected_delivery = ""
    if sap_doc and sap_doc.get("line_items"):
        for ln in sap_doc.get("line_items", []):
            desc = ln.get("description") or ln.get("material_id") or "item"
            qty = ln.get("quantity", 0)
            price = ln.get("unit_price", "0")
            delivery = ln.get("delivery_date", "")
            line_no = ln.get("line_no", "—")
            lines.append(f"  Line {line_no:>4}  |  {qty} x {desc[:40]:<40}  @ ${price}  delivery {delivery}")
        expected_delivery = sap_doc.get("expected_delivery_date", "")
    else:
        # Fallback paths for PR (items[]) or PO without SAP-doc round-trip
        raw_lines = payload.get("items") or payload.get("materials") or []
        for i, it in enumerate(raw_lines, start=1):
            desc = (it.get("material_text") or it.get("description")
                    or it.get("material_id") or "item")
            qty = it.get("quantity", 0)
            price = (it.get("net_price") or it.get("unit_price") or "0")
            delivery = it.get("delivery_date", "")
            lines.append(f"  Line {i*10}  |  {qty} x {desc[:40]:<40}  @ ${price}  delivery {delivery}")

    lines_text = "\n".join(lines) if lines else "  (no line items)"

    # v2.25 — Surface MOQ rounding rationale to the supplier when any line on
    # this PO was rounded up to meet a minimum-order-quantity rule. Pulled from
    # the work item payload (it has both qty_customer_need and moq), since the
    # SAP doc only shows the final ordered quantity.
    moq_note = ""
    raw_moq_lines = payload.get("materials") or payload.get("items") or []
    rounded_up = [m for m in raw_moq_lines if m.get("moq_applied")]
    if rounded_up:
        bullet_list = "\n".join(
            f"  • {m.get('description', m.get('material_id', '?'))}: "
            f"need {m.get('qty_customer_need')}, ordered {m.get('quantity')} "
            f"(MOQ {m.get('moq')})"
            for m in rounded_up
        )
        moq_note = (
            f"\nNote: the following line(s) have been rounded up to meet your "
            f"minimum order quantity:\n{bullet_list}\n"
        )

    delivery_block = (f"Expected delivery: {expected_delivery}\n"
                       if expected_delivery else "")

    # Build a deep-link to the SAP doc when it's a PO (so the supplier email
    # itself surfaces a way to view the authoritative SAP record). PRs don't
    # have a single-transaction display equivalent in the mock SAP, so we only
    # add the link for POs.
    sap_link_line = ""
    if is_po and doc_id:
        sap_link_line = (
            f"You can view this purchase order in SAP at:\n"
            f"  http://localhost:8001/app/transaction/ME23N?po_id={doc_id}\n\n"
        )

    body = (
        f"Dear {vendor_name or 'Supplier'},\n\n"
        f"Please find the details of our {doc_label.lower()} {doc_id} below. We would appreciate "
        f"acknowledgement of receipt and confirmation of the requested delivery dates.\n\n"
        f"{doc_label}: {doc_id}\n"
        f"Vendor: {vendor_name} ({vendor_id})\n"
        f"{delivery_block}"
        f"\nLine items:\n{lines_text}\n"
        f"{moq_note}"
        f"\n{sap_link_line}"
        f"If you need any clarification on this order, please reply to this email.\n\n"
        f"Kind regards,\n"
        f"Fanco Procurement Team\n"
    )

    subject = f"{doc_label} {doc_id} — please confirm"

    draft_payload = {
        "kind": "supplier_po",
        "to": "",  # would be vendor's email — operator fills in
        "subject": subject,
        "body": body,
        "case_id": case_id,
        "sap_document_id": doc_id,
        "vendor_id": vendor_id,
        "auto_generated_from_sap_doc": bool(sap_doc),
    }
    # v2.25 — generate the PO 'attachment' so the email draft surfaces a viewable
    # document, not just inline text. The attachment is an HTML render of the
    # authoritative SAP PO data and is served from /static/attachments/.
    attachment = None
    if is_po and sap_doc:
        attachment = _write_po_attachment_html(sap_doc, doc_id)
    if attachment:
        draft_payload["attachments"] = [
            {"url": attachment[0], "filename": attachment[1], "label": f"PO {doc_id} (HTML)"}
        ]
    _spawn_work_item(case_id=case_id, queue="email_draft",
                     kind="email.supplier_po", payload=draft_payload)
    audit.log_event(correlation_id, "hub", "supplier_po_draft_spawned",
                    {"doc_id": doc_id, "case_id": case_id,
                     "source": "sap_doc" if sap_doc else "payload_fallback",
                     "attachment": bool(attachment)},
                    case_id=case_id)



def describe_sap_work_item(item: dict) -> dict:
    """v2.16 — Human-readable description of a pending SAP write item.

    SAP Queue page shouldn't show raw `kind` strings + JSON dumps. This returns
    a structured dict with a strong title, a one-line plain-English summary,
    a small list of key facts, and an icon hint — so the queue page reads like
    a to-do list, not like a code dump."""
    kind = item.get("kind", "")
    payload = item.get("payload") or {}

    if kind == "sap.write.create_pr":
        items = payload.get("items", []) or []
        n = len(items)
        cc = payload.get("cost_center") or "—"
        vendor_id = ""
        for it in items:
            if it.get("vendor_id"):
                vendor_id = it["vendor_id"]
                break
        first_item = items[0] if items else {}
        return {
            "kind": kind,
            "title": "Create Purchase Requisition",
            "summary": (
                f"{n} item{'s' if n != 1 else ''} for cost center {cc}"
                + (f" — vendor {vendor_id}" if vendor_id else "")
            ),
            "icon": "📋",
            "key_facts": [
                ("Items", f"{n} line item{'s' if n != 1 else ''}"),
                ("Cost centre", cc),
                ("Requested by", payload.get("requester_id", "—")),
                ("First item", first_item.get("material_text", "—")),
            ],
            "queue_route": "purchase",  # v2.16 — PRs go to Purchase Creation queue
        }

    if kind == "sap.write.update_po_date":
        po_id = payload.get("po_id", "?")
        new_date = payload.get("new_date", "?")
        line_nos = payload.get("line_nos") or ([payload.get("line_no")] if payload.get("line_no") else [])
        n_lines = len([x for x in line_nos if x])
        return {
            "kind": kind,
            "title": f"Update Delivery Date — {po_id}",
            "summary": (
                f"Change promised delivery to {new_date} on "
                f"{n_lines or 'all'} line{'s' if (n_lines or 0) != 1 else ''}"
            ),
            "icon": "📅",
            "key_facts": [
                ("Purchase order", po_id),
                ("New delivery date", new_date),
                ("Lines affected", str(n_lines) if n_lines else "all"),
            ],
            "queue_route": "sap",
        }

    if kind == "sap.write.update_material_price":
        mid = payload.get("material_id", "?")
        new_price = payload.get("new_price", "?")
        currency = payload.get("currency", "")
        desc = ""
        try:
            m = mock_sap.lookup_material_by_id(mid)
            if m:
                desc = m.get("description", "")
        except Exception:
            pass
        return {
            "kind": kind,
            "title": "Update Material Price",
            "summary": (
                f"{desc + ' — ' if desc else ''}{mid} → ${new_price} {currency}"
            ),
            "icon": "💲",
            "key_facts": [
                ("Material", f"{desc} ({mid})" if desc else mid),
                ("New price", f"${new_price} {currency}"),
                ("Valid from", payload.get("valid_from", "—")),
            ],
            "queue_route": "sap",
        }

    if kind == "sap.write.update_material_lead_time":
        mid = payload.get("material_id", "?")
        new_lt = payload.get("new_lead_time_days", "?")
        delta = payload.get("delta_days")
        desc = ""
        try:
            m = mock_sap.lookup_material_by_id(mid)
            if m:
                desc = m.get("description", "")
        except Exception:
            pass
        return {
            "kind": kind,
            "title": "Update Material Lead Time",
            "summary": (
                f"{desc + ' — ' if desc else ''}{mid} → {new_lt} days"
                + (f" (+{delta})" if delta else "")
            ),
            "icon": "⏱",
            "key_facts": [
                ("Material", f"{desc} ({mid})" if desc else mid),
                ("New lead time", f"{new_lt} days"),
            ],
            "queue_route": "sap",
        }

    if kind == "sap.write.update_po_line_amendment":
        po_id = payload.get("po_id", "?")
        mid = payload.get("material_id", "?")
        new_price = payload.get("new_unit_price", "?")
        new_date = payload.get("new_delivery_date") or "(unchanged)"
        desc = ""
        try:
            m = mock_sap.lookup_material_by_id(mid)
            if m:
                desc = m.get("description", "")
        except Exception:
            pass
        return {
            "kind": kind,
            "title": f"Amend PO Line — {po_id}",
            "summary": (
                f"{desc + ' — ' if desc else ''}line for {mid}: "
                f"price → ${new_price}, delivery → {new_date}"
            ),
            "icon": "📝",
            "key_facts": [
                ("Purchase order", po_id),
                ("Material", f"{desc} ({mid})" if desc else mid),
                ("New unit price", f"${new_price}"),
                ("New delivery date", new_date),
            ],
            "queue_route": "sap",
        }

    if kind == "sap.write.create_sales_order":
        cid = payload.get("customer_id", "?")
        cname = payload.get("customer_name") or cid
        items = payload.get("items", []) or []
        n = len(items)
        total = 0
        currency = "AUD"
        for it in items:
            try:
                total += int(it.get("quantity", 0) or 0) * float(it.get("unit_price", 0) or 0)
            except Exception:
                pass
            currency = it.get("currency", currency)
        promised = payload.get("promised_dispatch_date", "—")
        return {
            "kind": kind,
            "title": f"Create Sales Order — {cname}",
            "summary": f"{n} line{'s' if n != 1 else ''} · ${total:,.0f} {currency} · ETA {promised}",
            "icon": "🧾",
            "key_facts": [
                ("Customer", f"{cname} ({cid})"),
                ("Lines", f"{n} item{'s' if n != 1 else ''}"),
                ("Total value", f"${total:,.2f} {currency}"),
                ("ETA", promised),
                ("Customer PO ref", payload.get("customer_po_reference") or "—"),
            ],
            "queue_route": "sap",
        }

    if kind == "purchase.create_po":  # v2.16 orphan-PO creation requests
        vendor_id = payload.get("vendor_id", "?")
        vendor_name = payload.get("vendor_name") or vendor_id
        materials = payload.get("materials", []) or []
        n = len(materials)
        return {
            "kind": kind,
            "title": f"Raise Purchase Order — {vendor_name}",
            "summary": f"{n} material{'s' if n != 1 else ''} need POs raised (orphan stock)",
            "icon": "📦",
            "key_facts": [
                ("Vendor", f"{vendor_name} ({vendor_id})"),
                ("Materials", str(n)),
                ("Reason", payload.get("reason", "Active SOs/PRs reference these materials with no live PO.")),
            ],
            "queue_route": "purchase",
        }

    # Default: keep technical for unknowns
    return {
        "kind": kind,
        "title": kind.replace("sap.write.", "").replace("_", " ").title() if kind else "SAP Action",
        "summary": _action_summary(kind, payload),
        "icon": "⚙",
        "key_facts": [],
        "queue_route": "sap",
    }


def _action_summary(kind: str | None, payload: dict) -> str:
    if kind == "sap.write.create_pr":
        return f"Purchase requisition with {len(payload.get('items', []))} item(s)"
    if kind == "sap.write.update_po_date":
        return (f"Update PO {payload.get('po_id')} delivery date to "
                f"{payload.get('new_date')}")
    if kind == "sap.write.update_material_price":
        return (f"Update price for {payload.get('material_id')} to "
                f"{payload.get('new_price')} {payload.get('currency', '')}")
    return "Action TBD"


def recommended_action_for_case(case_id: str, current_item_id: str) -> dict | None:
    """For a human.review work item, find a linked sap.write.* on the same case
    and return a structured 'recommended action' description for the UI.

    Returns:
        {
            "kind": "sap.write.update_po_date",
            "summary_short": "Update PO00007821 delivery date to 2026-05-15",
            "summary_detail": "Change delivery date on lines 10, 20, 30, 40 of PO00007821 from 2026-04-15 → 2026-05-15.",
            "approve_label": "Approve and execute in SAP",
            "sap_write_item_id": "<uuid>",
        }
        or None if there's no associated SAP write.
    """
    sap_items = db.list_work_items(case_id=case_id, queue="sap", status="pending")
    if not sap_items:
        return None
    target = sap_items[0]
    kind = target.get("kind")
    payload = target.get("payload", {})

    if kind == "sap.write.update_po_date":
        po_id = payload.get("po_id", "?")
        new_date = payload.get("new_date", "?")
        # Look up the PO's current line numbers and original date for a richer description
        try:
            po_detail = mock_sap.lookup_purchase_order(po_id)
        except Exception:
            po_detail = None
        if po_detail and po_detail.get("line_items"):
            line_nos = [li.get("line_no") for li in po_detail["line_items"]]
            line_str = ", ".join(str(n) for n in line_nos)
            orig_date = po_detail["line_items"][0].get("delivery_date", "?")
            detail = (f"Change delivery date on lines {line_str} of "
                      f"PO {po_id} from {orig_date} → {new_date}.")
        else:
            detail = f"Update PO {po_id} delivery date to {new_date}."
        return {
            "kind": kind,
            "summary_short": f"Update PO {po_id} delivery date to {new_date}",
            "summary_detail": detail,
            "approve_label": "Approve & execute in SAP",
            "sap_write_item_id": target.get("item_id"),
        }

    if kind == "sap.write.create_pr":
        n = len(payload.get("items", []))
        return {
            "kind": kind,
            "summary_short": f"Create purchase requisition ({n} item{'s' if n != 1 else ''})",
            "summary_detail": f"Create a new PR in SAP for {n} item(s) with the parsed details.",
            "approve_label": "Approve & create PR in SAP",
            "sap_write_item_id": target.get("item_id"),
        }

    if kind == "sap.write.update_material_price":
        mid = payload.get("material_id", "?")
        new_price = payload.get("new_price")
        currency = payload.get("currency", "")
        # Resolve old price + description for a richer recommendation
        old_price_str = "?"
        desc = ""
        try:
            m = mock_sap.lookup_material_by_id(mid)
            if m:
                desc = m.get("description", "")
                # Prefer pricing[current_year], fall back to list_price
                from datetime import date as _date
                yr = str(_date.today().year)
                pricing = m.get("pricing") or {}
                old_price = pricing.get(yr, {}).get("price") or m.get("list_price")
                if old_price is not None:
                    old_price_str = str(old_price)
        except Exception:
            pass
        return {
            "kind": kind,
            "summary_short": f"Update price for {mid} to {new_price} {currency}",
            "summary_detail": (
                f"Change list price on material {mid}"
                f"{' — ' + desc if desc else ''} from "
                f"{old_price_str} → {new_price} {currency} effective "
                f"{payload.get('valid_from', 'immediately')}. After approval, "
                f"verify in MD04 (list price field in the header)."
            ),
            "approve_label": "Approve & update price in SAP",
            "sap_write_item_id": target.get("item_id"),
        }

    if kind == "sap.write.update_material_lead_time":
        mid = payload.get("material_id", "?")
        new_lt = payload.get("new_lead_time_days")
        return {
            "kind": kind,
            "summary_short": f"Update lead time for {mid} to {new_lt} days",
            "summary_detail": f"Change planned lead time on {mid} to {new_lt} days. Reason: {payload.get('reason','')[:80]}",
            "approve_label": "Approve & update lead time",
            "sap_write_item_id": target.get("item_id"),
        }

    if kind == "sap.write.create_sales_order":
        cid = payload.get("customer_id", "?")
        cname = payload.get("customer_name", "")
        n = len(payload.get("items", []))
        promised = payload.get("promised_dispatch_date", "?")
        return {
            "kind": kind,
            "summary_short": f"Create sales order for {cid} ({n} line{'s' if n != 1 else ''})",
            "summary_detail": (
                f"Issue a new sales order in SAP for {cname or cid} — "
                f"{n} line item(s), ETA {promised}. "
                f"After approval, hub will auto-draft the order confirmation email "
                f"with the SO number filled in, ready for review and send."
            ),
            "approve_label": "Approve & create sales order",
            "sap_write_item_id": target.get("item_id"),
        }

    return {
        "kind": kind,
        "summary_short": "Execute SAP action",
        "summary_detail": _action_summary(kind, payload),
        "approve_label": "Approve & execute in SAP",
        "sap_write_item_id": target.get("item_id"),
    }
