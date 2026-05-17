"""
FastAPI application v2.

Routes:
  GET  /                           main pipeline view
  POST /api/process                run an email through the hub
  GET  /api/samples                list sample emails
  GET  /queue/sap                  SAP work queue
  GET  /queue/human                human review queue
  GET  /queue/email                email-draft queue
  GET  /queue/{queue}/{item_id}    work item detail
  POST /api/work/{item_id}/sap-execute   hub triggers SAP write
  POST /api/work/{item_id}/human-decide  human approves/rejects
  POST /api/work/{item_id}/draft-send    human sends a drafted email
  GET  /case/{case_id}             case detail (full lifecycle)
  GET  /audit                      full audit log
  GET  /audit/case/{case_id}       trace for one case
  GET  /policies                   policy editor
  POST /api/policies               save policy
  GET  /sap                        SAP documents
  POST /api/reset                  wipe demo data
  GET  /api/queue-counts           json counts (for masthead badges)
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from . import db, orchestrator

BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
POLICY_PATH = BASE_DIR / "policies" / "procurement.yaml"


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(title="Compliance Approval Hub v2", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
templates = Jinja2Templates(directory=TEMPLATES_DIR)


# Make queue counts available in every template via context processor
def _global_context() -> dict:
    return {"queue_counts": db.queue_counts()}


# ---------- Pages ----------

@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    """v2.14 — Inbox page rebuilt as a real two-pane email client.
    Left rail = unread sample emails. Right pane = preview + actions."""
    return templates.TemplateResponse(request, "inbox.html", {
        "active": "inbox", **_global_context(),
    })


@app.get("/api/inbox/samples")
def api_inbox_samples():
    """Return the sample-email list annotated with processing status.
    A sample is 'processed' if there's a case whose raw_email_body matches
    AND the case is in a terminal state (its work items are completed/sent/rejected).

    Intent-hint tags are inferred from the label so the inbox row can show
    a small chip (PO DELAY / PRICE UPDATE / etc.) without re-parsing."""
    from data.sample_emails import SAMPLE_EMAILS
    all_cases = db.list_cases(limit=500)
    case_by_body = {c.get("raw_email_body", "").strip(): c for c in all_cases if c.get("raw_email_body")}

    def derive_tag(label: str) -> str:
        l = (label or "").lower()
        if "b2b order" in l and "mixed" in l:        return "MIXED B2B"
        if "b2b order" in l:                         return "B2B ORDER"
        if "retail consumer" in l:                   return "RETAIL"
        if "supplier amendment" in l:                return "SUPPLIER"
        if "customer enquiry" in l or "pricing" in l: return "ENQUIRY"
        if "po delay" in l:                          return "PO DELAY"
        if "price update" in l:                      return "PRICE UPDATE"
        return "REVIEW"

    def derive_sender(body: str) -> tuple[str, str]:
        sender = ""
        subject = ""
        for line in body.split("\n")[:6]:
            if line.startswith("From:"):
                sender = line[5:].strip()
            elif line.startswith("Subject:"):
                subject = line[8:].strip()
        return sender, subject

    items = []
    for idx, s in enumerate(SAMPLE_EMAILS):
        body = s.get("body", "")
        sender, subject = derive_sender(body)
        body_stripped = body.strip()
        case = case_by_body.get(body_stripped)
        case_id = case.get("case_id") if case else None

        # Determine if processed (terminal state) vs in-flight
        status = "unread"
        case_status = None
        if case:
            items_for_case = db.list_work_items(case_id=case["case_id"])
            non_terminal = [w for w in items_for_case
                            if w.get("status") not in ("completed", "rejected", "sent")]
            if not items_for_case:
                status = "unread"
            elif non_terminal:
                status = "in_review"
            else:
                status = "processed"
            case_status = case.get("status")

        items.append({
            "idx": idx,
            "label": s.get("label", ""),
            "summary": s.get("summary", ""),
            "sender": sender,
            "subject": subject,
            "body": body,
            "tag": derive_tag(s.get("label", "")),
            "status": status,
            "case_id": case_id,
            "case_status": case_status,
        })

    return {
        "items": items,
        "counts": {
            "unread": sum(1 for it in items if it["status"] == "unread"),
            "in_review": sum(1 for it in items if it["status"] == "in_review"),
            "processed": sum(1 for it in items if it["status"] == "processed"),
        },
    }


@app.get("/control", response_class=HTMLResponse)
def control_room(request: Request):
    """v2.13 — Operational Control Room. Single-page live view of the
    governance pipeline: agent status, decision graph for the most recent
    case, why-flagged drawer, audit timeline, SAP ghost terminal."""
    from data.sample_emails import SAMPLE_EMAILS
    # Find the most recent case to pre-populate the panels
    cases = db.list_cases(limit=1)
    latest_case_id = cases[0]["case_id"] if cases else None
    return templates.TemplateResponse(request, "control_room.html", {
        "samples": SAMPLE_EMAILS,
        "latest_case_id": latest_case_id,
        "active": "control",
        **_global_context(),
    })


@app.get("/api/control/snapshot")
def api_control_snapshot(case_id: str = ""):
    """JSON snapshot of one case for the Control Room: email, parse,
    enrichment, policy flags, work items, audit events, risk + confidence
    rollup. Computed fresh each call (cheap; everything is in db/audit)."""
    # Resolve case
    if not case_id:
        cases = db.list_cases(limit=1)
        if not cases:
            return {"empty": True}
        case_id = cases[0]["case_id"]
    case = db.get_case(case_id)
    if not case:
        return {"empty": True, "note": f"Case {case_id} not found"}

    items = db.list_work_items(case_id=case_id)
    events = db.list_audit(case_id=case_id, limit=200)

    # Pick the canonical parsed_email payload (whichever item has it)
    parsed = {}
    enrichment = {}
    policy_eval = {}
    for it in items:
        p = it.get("payload") or {}
        if "parsed_email" in p and not parsed:
            parsed = p["parsed_email"]
        if "enrichment" in p and not enrichment:
            enrichment = p["enrichment"]
        if "policy_evaluation" in p and not policy_eval:
            policy_eval = p["policy_evaluation"]

    # Risk score — weighted aggregation of policy violations.
    # policy_evaluation.violations is the canonical merged list from the
    # policy engine (it already incorporates SAP enrichment flags as
    # sap.flag.* entries with proper severity).
    sev_weight = {"info": 5, "warn": 25, "block": 60}
    risk_score = 0
    violations = policy_eval.get("violations") or []
    for f in violations:
        if not isinstance(f, dict):
            continue
        sev = (f.get("severity") or "info").lower()
        risk_score += sev_weight.get(sev, 10)
    risk_score = min(risk_score, 100)
    risk_band = "LOW" if risk_score < 30 else ("MEDIUM" if risk_score < 65 else "HIGH")

    confidence = parsed.get("confidence")
    confidence_pct = int((confidence or 0) * 100) if confidence else None

    decision = policy_eval.get("decision") or "auto_approve"
    recommendation_label = {
        "auto_approve": "AUTO-APPROVE",
        "human_review": "HUMAN REVIEW",
        "block": "BLOCK",
        "kyc_required": "COMPLIANCE REVIEW",
    }.get(decision, decision.upper())
    recommendation_class = {
        "auto_approve": "good",
        "human_review": "warn",
        "block": "bad",
        "kyc_required": "warn",
    }.get(decision, "warn")

    return {
        "case_id": case_id,
        "case": case,
        "parsed_email": parsed,
        "enrichment": enrichment,
        "policy_evaluation": policy_eval,
        "work_items": items,
        "audit_events": events,
        "risk_score": risk_score,
        "risk_band": risk_band,
        "confidence_pct": confidence_pct,
        "recommendation_label": recommendation_label,
        "recommendation_class": recommendation_class,
    }


@app.get("/queue/{queue}", response_class=HTMLResponse)
def queue_page(request: Request, queue: str, show: str = "pending"):
    if queue not in ("sap", "human", "email", "compliance", "purchase"):
        raise HTTPException(404, "Unknown queue")
    queue_key = "email_draft" if queue == "email" else queue
    if show == "all":
        items = db.list_work_items(queue=queue_key)
    elif show == "completed":
        items = db.list_work_items(queue=queue_key, status="completed")
    else:  # pending (default)
        items = db.list_work_items(queue=queue_key, status="pending")
    counts = db.queue_counts().get(queue_key, {})

    # v2.16 — for SAP and Purchase queues, attach a human-readable description
    # to each item so the queue page doesn't show raw kind strings.
    if queue in ("sap", "purchase"):
        for it in items:
            try:
                it["describe"] = orchestrator.describe_sap_work_item(it)
            except Exception:
                it["describe"] = {
                    "title": it.get("kind", ""), "summary": "", "icon": "⚙", "key_facts": [],
                }

    return templates.TemplateResponse(request, f"queue_{queue}.html", {
        "items": items, "queue": queue, "active": f"queue_{queue}",
        "show": show,
        "queue_pending_count": counts.get("pending", 0),
        "queue_completed_count": counts.get("completed", 0),
        **_global_context(),
    })


@app.get("/queue/{queue}/{item_id}", response_class=HTMLResponse)
def queue_item(request: Request, queue: str, item_id: str):
    if queue not in ("sap", "human", "email", "compliance", "purchase"):
        raise HTTPException(404, "Unknown queue")
    item = db.get_work_item(item_id)
    if not item:
        raise HTTPException(404, "Work item not found")
    case = db.get_case(item["case_id"])
    # v2.10: recommended action for human review — what would Approve actually do?
    recommended_action = None
    if queue == "human" and item.get("status") == "pending":
        try:
            recommended_action = orchestrator.recommended_action_for_case(
                item["case_id"], item_id)
        except Exception:
            recommended_action = None
    # v2.16 — attach human-readable description for SAP / Purchase items
    describe = None
    if queue in ("sap", "purchase"):
        try:
            describe = orchestrator.describe_sap_work_item(item)
        except Exception:
            describe = None
    return templates.TemplateResponse(request, f"queue_{queue}_item.html", {
        "item": item, "case": case, "queue": queue,
        "recommended_action": recommended_action,
        "describe": describe,
        "active": f"queue_{queue}", **_global_context(),
    })


@app.get("/case/{case_id}", response_class=HTMLResponse)
def case_detail(request: Request, case_id: str):
    case = db.get_case(case_id)
    if not case:
        raise HTTPException(404, "Case not found")
    work_items = db.list_work_items(case_id=case_id)
    audit_entries = db.list_audit(case_id=case_id)
    return templates.TemplateResponse(request, "case_detail.html", {
        "case": case, "work_items": work_items, "audit_entries": audit_entries,
        "active": "cases", **_global_context(),
    })


@app.get("/cases", response_class=HTMLResponse)
def cases_list(request: Request, status: str | None = None):
    """List of all cases — the 'history of everything that's flowed through' view."""
    cases = db.list_cases(status=status)
    # Compute summary counts for the filter toggle
    all_cases = db.list_cases(limit=10000)
    counts = {"all": len(all_cases)}
    for c in all_cases:
        counts[c["status"]] = counts.get(c["status"], 0) + 1
    return templates.TemplateResponse(request, "cases.html", {
        "cases": cases, "active": "cases", "current_status": status,
        "status_counts": counts,
        **_global_context(),
    })


@app.get("/audit", response_class=HTMLResponse)
def audit_page(request: Request):
    entries = db.list_audit(limit=300)
    return templates.TemplateResponse(request, "audit.html", {
        "entries": entries, "filtered_by": None, "filter_type": None,
        "active": "audit", **_global_context(),
    })


@app.get("/audit/case/{case_id}", response_class=HTMLResponse)
def audit_for_case(request: Request, case_id: str):
    entries = db.list_audit(case_id=case_id)
    return templates.TemplateResponse(request, "audit.html", {
        "entries": entries, "filtered_by": case_id, "filter_type": "case",
        "active": "audit", **_global_context(),
    })


@app.get("/policies", response_class=HTMLResponse)
def policies_page(request: Request):
    yaml_text = POLICY_PATH.read_text()
    return templates.TemplateResponse(request, "policies.html", {
        "yaml_text": yaml_text, "active": "policies", **_global_context(),
    })


@app.get("/sap", response_class=HTMLResponse)
def sap_page(request: Request):
    docs = db.list_sap_documents()
    return templates.TemplateResponse(request, "sap.html", {
        "docs": docs, "active": "sap", **_global_context(),
    })


# ---------- Reports (v2.7) ----------

@app.get("/reports", response_class=HTMLResponse)
def reports_index(request: Request):
    """List page — cards for each available analytical report."""
    from .reports.engine import REPORTS_CATALOGUE
    catalogue = [
        {"kind": k, "name": v["name"], "description": v["description"]}
        for k, v in REPORTS_CATALOGUE.items()
    ]
    return templates.TemplateResponse(request, "reports.html", {
        "catalogue": catalogue, "active": "reports", **_global_context(),
    })


@app.get("/reports/{report_kind}", response_class=HTMLResponse)
def report_detail(request: Request, report_kind: str):
    """Run the report against live SAP data + render result."""
    from .reports import engine
    from . import audit as audit_mod
    import uuid
    if report_kind not in engine.REPORTS_CATALOGUE:
        raise HTTPException(404, f"Unknown report: {report_kind}")
    correlation_id = f"report-{uuid.uuid4().hex[:8]}"
    audit_mod.log_event(correlation_id, "report_engine", "report_started",
                        {"report_kind": report_kind})
    result = engine.run_report(report_kind)
    audit_mod.log_event(correlation_id, "report_engine", "report_completed",
                        {"report_kind": report_kind,
                         "row_count": result.get("row_count", 0)})
    return templates.TemplateResponse(request, "report_detail.html", {
        "report_kind": report_kind,
        "result": result,
        "active": "reports",
        **_global_context(),
    })


@app.post("/api/reports/{report_kind}/export")
def api_report_export(report_kind: str):
    """CSV download of a report. Re-runs the report fresh so the CSV
    matches what's on screen at the moment of export."""
    from fastapi.responses import Response
    from .reports import engine
    from datetime import datetime as _dt
    import csv, io
    if report_kind not in engine.REPORTS_CATALOGUE:
        raise HTTPException(404, f"Unknown report: {report_kind}")
    result = engine.run_report(report_kind)

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    if result.get("views"):
        # Open-commitment-summary case: two views in one CSV
        for view_name, view in result["views"].items():
            writer.writerow([f"-- {view['title']} --"])
            writer.writerow([label for _, label in view["columns"]])
            for row in view["rows"]:
                writer.writerow([str(row.get(k, "")) for k, _ in view["columns"]])
            writer.writerow([])
    else:
        writer.writerow([label for _, label in result["columns"]])
        for row in result["rows"]:
            writer.writerow([str(row.get(k, "")) for k, _ in result["columns"]])

    timestamp = _dt.utcnow().strftime("%Y%m%d_%H%M%S")
    filename = f"{report_kind}_{timestamp}.csv"
    return Response(
        content=buf.getvalue().encode("utf-8-sig"),
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": "text/csv; charset=utf-8",
        },
        media_type="text/csv",
    )


@app.post("/api/reports/vendor_scorecard/export-html")
def api_report_export_html(supplier: str = ""):
    """v2.13 — Export vendor scorecard as a clean, single-file HTML
    performance review suitable for sending to the supplier. Strips internal
    fields (PO IDs, contract pricing, our notes). Compact (<30 KB). Inline
    CSS so it renders standalone in any browser or email client."""
    from fastapi.responses import Response
    from .reports import engine
    from datetime import datetime as _dt

    result = engine.run_report("vendor_scorecard")
    rows = result.get("rows", [])

    # Filter to a single supplier if requested. Report uses fields
    # `vendor_id` + `name` (not supplier_*).
    selected = []
    if supplier:
        s_lower = supplier.lower().strip()
        for r in rows:
            if (s_lower in (r.get("name", "") or "").lower()
                    or s_lower == (r.get("vendor_id", "") or "").lower()):
                selected.append(r)
    else:
        selected = rows

    today = _dt.utcnow().strftime("%d %B %Y")
    period = result.get("period", "current year")

    # Build the HTML — inline CSS, no external deps, small footprint
    if len(selected) == 1:
        v = selected[0]
        otr = v.get("on_time_rate_pct", 0)
        verdict = ("performance is strong" if otr >= 95
                   else "performance is acceptable but watch-listed" if otr >= 85
                   else "performance requires improvement" if otr >= 75
                   else "performance is below acceptable threshold")
        rating_class = ("strong" if otr >= 95
                        else "acceptable" if otr >= 85
                        else "watch" if otr >= 75 else "poor")
        body = f"""
  <header>
    <div class="brand">FANCO PROCUREMENT</div>
    <h1>Vendor Performance Review</h1>
    <div class="meta">Prepared {today} · Period: {period}</div>
  </header>
  <section class="vendor-block">
    <h2>{_html_esc(v.get('name','—'))}</h2>
    <p class="vendor-id">Supplier ID: {_html_esc(v.get('vendor_id','—'))}</p>
    <div class="grid">
      <div class="metric metric-{rating_class}">
        <div class="metric-label">On-time Delivery</div>
        <div class="metric-value">{otr}%</div>
        <div class="metric-sub">{verdict}</div>
      </div>
      <div class="metric">
        <div class="metric-label">Total POs ({period})</div>
        <div class="metric-value">{v.get('total_pos',0)}</div>
      </div>
      <div class="metric">
        <div class="metric-label">Average PO Value</div>
        <div class="metric-value">${_fmt_money(v.get('avg_po_value',0))}</div>
      </div>
    </div>
    <h3>Summary</h3>
    <p>This review summarises our procurement records with {_html_esc(v.get('name',''))}
    for {period}. {verdict.capitalize()}.</p>
    <p>We value our supply partnership and welcome a conversation about
    delivery performance. Please contact our procurement team for any
    clarifications or improvement initiatives.</p>
    <p class="footer-note">Confidential · For supplier review only.
    Prepared by Fanco Procurement Compliance Hub.</p>
  </section>"""
    else:
        rows_html = ""
        for v in selected[:30]:
            otr = v.get("on_time_rate_pct", 0)
            klass = "strong" if otr >= 95 else "acceptable" if otr >= 85 else "watch" if otr >= 75 else "poor"
            rows_html += f"""
      <tr class="row-{klass}">
        <td>{_html_esc(v.get('name','—'))}</td>
        <td>{otr}%</td>
        <td>{v.get('total_pos',0)}</td>
        <td>${_fmt_money(v.get('avg_po_value',0))}</td>
      </tr>"""
        body = f"""
  <header>
    <div class="brand">FANCO PROCUREMENT</div>
    <h1>Vendor Performance Summary</h1>
    <div class="meta">Prepared {today} · Period: {period}</div>
  </header>
  <section>
    <table>
      <thead><tr><th>Supplier</th><th>On-time %</th><th>Total POs</th><th>Avg PO Value</th></tr></thead>
      <tbody>{rows_html}</tbody>
    </table>
    <p class="footer-note">Confidential · Internal procurement summary.</p>
  </section>"""

    html = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Vendor Performance Review</title>
<style>
  body {{ font-family: Georgia, 'Times New Roman', serif; background: #f4ede0; color: #1a1410; margin: 0; padding: 2rem; }}
  .doc {{ max-width: 720px; margin: 0 auto; background: #fffdf6; padding: 2.5rem 2.8rem; border: 1px solid #c4b89e; box-shadow: 0 2px 12px rgba(0,0,0,0.04); }}
  header {{ border-bottom: 2px solid #1a1410; padding-bottom: 1rem; margin-bottom: 1.5rem; }}
  .brand {{ font-family: 'Courier New', monospace; font-size: 0.7rem; letter-spacing: 0.2em; color: #8a7c6a; margin-bottom: 0.3rem; }}
  h1 {{ font-size: 1.7rem; margin: 0 0 0.3rem; letter-spacing: -0.01em; }}
  .meta {{ font-family: 'Courier New', monospace; font-size: 0.78rem; color: #4a3f33; }}
  h2 {{ font-size: 1.3rem; margin: 0 0 0.2rem; }}
  h3 {{ font-size: 1rem; margin-top: 1.4rem; }}
  .vendor-id {{ font-family: 'Courier New', monospace; font-size: 0.78rem; color: #8a7c6a; margin-top: 0; }}
  .grid {{ display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 0.8rem; margin: 1.2rem 0; }}
  .metric {{ background: #f4ede0; border: 1px solid #c4b89e; padding: 0.85rem 1rem; }}
  .metric-label {{ font-family: 'Courier New', monospace; font-size: 0.65rem; letter-spacing: 0.12em; color: #8a7c6a; text-transform: uppercase; }}
  .metric-value {{ font-size: 1.8rem; font-weight: 600; margin: 0.2rem 0; }}
  .metric-sub {{ font-size: 0.78rem; color: #4a3f33; }}
  .metric-strong .metric-value {{ color: #2a6f3a; }}
  .metric-acceptable .metric-value {{ color: #2a5552; }}
  .metric-watch .metric-value {{ color: #b54a1f; }}
  .metric-poor .metric-value {{ color: #8b1e2c; }}
  p {{ line-height: 1.55; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 0.5rem; font-size: 0.88rem; }}
  th, td {{ padding: 0.5rem 0.6rem; text-align: left; border-bottom: 1px solid #c4b89e; }}
  th {{ font-family: 'Courier New', monospace; font-size: 0.7rem; letter-spacing: 0.06em; text-transform: uppercase; color: #4a3f33; background: #f4ede0; }}
  .row-poor td {{ color: #8b1e2c; }}
  .row-watch td {{ color: #b54a1f; }}
  .footer-note {{ font-size: 0.7rem; color: #8a7c6a; text-align: center; margin-top: 2rem; padding-top: 1rem; border-top: 1px solid #c4b89e; font-style: italic; }}
</style></head><body><div class="doc">{body}</div></body></html>"""

    filename = (f"vendor-review-{supplier.replace(' ', '_')}.html"
                if supplier else "vendor-scorecard.html")
    return Response(
        content=html.encode("utf-8"),
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": "text/html; charset=utf-8",
        },
        media_type="text/html",
    )


def _html_esc(s: str) -> str:
    return (str(s or "")
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&#39;"))


def _fmt_money(v) -> str:
    try:
        return f"{float(v):,.2f}"
    except (TypeError, ValueError):
        return "0.00"


# ---------- API ----------

class ProcessRequest(BaseModel):
    email_body: str


@app.post("/api/process")
def api_process(req: ProcessRequest):
    if not req.email_body.strip():
        raise HTTPException(400, "Empty email body")
    try:
        result = orchestrator.process_email(req.email_body)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})
    return result.model_dump(mode="json")


@app.post("/api/process-sale")
def api_process_sale(req: ProcessRequest):
    """v2.8 — sales-side intake. Routes through the sales agent + KYC compliance
    policy. Sales orders to KYC-verified business customers pass through.
    Non-verified business customers (or high-value transactions with risk
    indicators) get blocked into the compliance queue with required documents.
    Consumer customers pass through (different regulatory regime)."""
    if not req.email_body.strip():
        raise HTTPException(400, "Empty email body")
    try:
        result = orchestrator.process_sale(req.email_body)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})
    return result


class SAPExecuteRequest(BaseModel):
    approved_by: str | None = None


@app.post("/api/work/{item_id}/sap-execute")
def api_sap_execute(item_id: str, req: SAPExecuteRequest):
    res = orchestrator.execute_sap_work_item(item_id, req.approved_by or "demo")
    # v2.20 — after a successful purchase.create_po, redirect to the supplier
    # email draft that was auto-spawned by orchestrator post-write.
    # v2.24 — also redirect after supplier amendment PO-line patch completes.
    if res.get("ok") and res.get("status") == "completed":
        item = db.get_work_item(item_id)
        if item and item.get("kind") in ("purchase.create_po", "sap.write.create_pr",
                                          "sap.write.update_po_line_amendment"):
            # Find the most-recently-spawned supplier draft for this case
            drafts = db.list_work_items(case_id=item["case_id"],
                                         queue="email_draft", status="pending")
            supplier_drafts = [d for d in drafts
                                if d.get("kind") in ("email.supplier_po",
                                                      "email.supplier_amendment_response")]
            target_draft = (supplier_drafts[-1] if supplier_drafts
                             else (drafts[-1] if drafts else None))
            if target_draft:
                res["redirect_url"] = f"/queue/email/{target_draft['item_id']}"
    return res


class HumanDecisionRequest(BaseModel):
    decision: str
    note: str = ""


@app.post("/api/work/{item_id}/human-decide")
def api_human_decide(item_id: str, req: HumanDecisionRequest):
    res = orchestrator.decide_human_review(item_id, req.decision, req.note)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Failed"))
    # v2.18 — On approval, redirect the reviewer straight to the pending
    # email draft for this case (one-click path: Approve → Send → Control Room).
    if req.decision == "approved":
        item = db.get_work_item(item_id)
        if item:
            drafts = db.list_work_items(case_id=item["case_id"],
                                         queue="email_draft", status="pending")
            if drafts:
                res["redirect_url"] = f"/queue/email/{drafts[-1]['item_id']}"
    return res


class DraftSendRequest(BaseModel):
    body: str | None = None
    subject: str | None = None


@app.post("/api/work/{item_id}/draft-send")
def api_draft_send(item_id: str, req: DraftSendRequest):
    res = orchestrator.send_email_draft(item_id, req.body, req.subject)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Failed"))
    # v2.25 — Smart redirect: if there are still pending purchase items on this
    # case (the multi-vendor PO flow common to Email 5 / CoolTech), return the
    # reviewer to Purchase Creation to work the next one. Otherwise return to
    # the Control Room.
    item = db.get_work_item(item_id)
    pending_purchases: list = []
    if item:
        pending_purchases = db.list_work_items(
            case_id=item["case_id"], queue="purchase", status="pending"
        )
    if pending_purchases:
        res["redirect_url"] = "/queue/purchase"
        res["next_destination_label"] = (
            f"Returning to Purchase Creation — {len(pending_purchases)} "
            f"more PO{'s' if len(pending_purchases) != 1 else ''} to raise"
        )
    else:
        res["redirect_url"] = "/control"
        res["next_destination_label"] = "Returning to Control Room"
    return res


class PolicyUpdate(BaseModel):
    yaml_text: str


@app.post("/api/policies")
def api_update_policies(req: PolicyUpdate):
    try:
        import yaml
        parsed = yaml.safe_load(req.yaml_text)
        if "rules" not in parsed:
            raise ValueError("Missing 'rules' key")
    except Exception as e:
        raise HTTPException(400, f"Invalid YAML: {e}")
    POLICY_PATH.write_text(req.yaml_text)
    return {"ok": True, "rule_count": len(parsed.get("rules", []))}


@app.post("/api/reset")
def api_reset():
    from . import mock_inbox, mock_sap
    db.reset_db()
    mock_inbox.reset_corpus()
    # Also reset SAP-side dynamic state (legacy PO dates, posted documents)
    try:
        mock_sap._safe_post("/api/reset", {})
    except Exception:
        pass  # SAP service may not be running — non-fatal
    return {"ok": True}


@app.get("/api/samples")
def api_samples():
    from data.sample_emails import SAMPLE_EMAILS
    return SAMPLE_EMAILS


@app.get("/api/queue-counts")
def api_queue_counts():
    return db.queue_counts()


@app.post("/api/ask-sap")
def api_ask_sap(req: dict):
    """Reviewer asks the SAP agent a question. The agent picks one bounded
    query, Python runs it, returns answer + queries-run + sample rows."""
    from .agents import sap_agent
    question = (req.get("question") or "").strip()
    case_id = req.get("case_id")
    if not question:
        raise HTTPException(400, "Empty question")
    if not case_id:
        raise HTTPException(400, "Missing case_id")

    # Pull case context from the work item / parsed email so the agent sees
    # what materials, vendors, POs are involved.
    items = db.list_work_items(case_id=case_id, queue="human", limit=1)
    item = items[0] if items else {}
    payload = item.get("payload") or {}
    parsed = payload.get("parsed_email") or payload.get("parsed") or {}
    requester = parsed.get("requester") or {}
    # Requester might be a dict {name, email} or a plain email string
    requester_display = requester.get("email") if isinstance(requester, dict) else requester
    case_context = {
        "requester": requester_display,
        "vendor_name": parsed.get("vendor_name"),
        "referenced_po": parsed.get("referenced_po"),
        "referenced_material": parsed.get("referenced_material"),
        "total": parsed.get("total_amount") or parsed.get("total"),
        "items": parsed.get("items") or [],
    }

    correlation_id = f"chat-{case_id}"
    return sap_agent.ask_sap(question, case_context, correlation_id, case_id)


@app.post("/api/case-refined")
def api_case_refined(req: dict):
    """v2.15 — Human Review case-aware refined queries. Reads materials from
    the case's parsed_email.items[], runs the chosen refined query per material
    (or once for vendor), returns stacked refined snapshots.

    Used by the 'stock check (all materials)' chip on Human Review when the
    case has multiple materials (e.g. customer enquiry, multi-line orders)."""
    from . import mock_sap, audit
    from .agents.sap_agent import _run_refined_query

    kind = (req.get("kind") or "").strip()
    if kind not in ("stock_check", "recent_sales", "vendor_open_pos"):
        raise HTTPException(400, f"Unknown refined query kind: {kind}")

    case_id = req.get("case_id")
    if not case_id:
        raise HTTPException(400, "Missing case_id")

    case = db.get_case(case_id)
    if not case:
        raise HTTPException(404, f"Case {case_id} not found")
    payload = case.get("payload") or {}
    parsed = (payload.get("parsed_email") if isinstance(payload.get("parsed_email"), dict)
              else payload.get("parsed_email") or {})
    if not parsed:
        # case payload may have wider structure; try other fields
        parsed = payload.get("parsed") or {}

    materials: list[dict] = []
    vendor_ref = None
    items = parsed.get("items") or payload.get("items") or []
    for it in items:
        ref = it.get("material_id") or it.get("description")
        if ref and not any(m["ref"] == ref for m in materials):
            materials.append({
                "ref": ref,
                "label": it.get("description") or ref,
            })
        if not vendor_ref and it.get("vendor_id"):
            vendor_ref = it["vendor_id"]
    if not vendor_ref:
        vendor_ref = parsed.get("vendor_id") or parsed.get("vendor_name")

    audit.log_event(f"chat-{case_id}", "sap_agent", "case_refined_query",
                    {"kind": kind, "materials_count": len(materials),
                     "vendor_ref": vendor_ref or ""},
                    case_id=case_id)

    results = []
    if kind == "vendor_open_pos":
        if not vendor_ref:
            return {"results": [],
                    "note": "No vendor on this case to query."}
        r = _run_refined_query("vendor_open_pos", {"vendor_name_or_id": vendor_ref})
        r["subject_label"] = f"Vendor: {vendor_ref}"
        results.append(r)
    elif kind == "stock_check":
        if not materials:
            return {"results": [], "note": "No materials on this case."}
        for m in materials:
            r = _run_refined_query("stock_check", {"material_id_or_description": m["ref"]})
            r["subject_label"] = f"Material: {m['label']}"
            results.append(r)
    elif kind == "recent_sales":
        if not materials:
            return {"results": [], "note": "No materials on this case."}
        for m in materials:
            r = _run_refined_query("recent_sales", {
                "material_id_or_description": m["ref"], "days_back": 90,
            })
            r["subject_label"] = f"Material: {m['label']}"
            results.append(r)

    return {"kind": kind, "results": results}


@app.post("/api/sap-queue-refined")
def api_sap_queue_refined(req: dict):
    """v2.12 — Pre-approval verification using refined queries (NOT raw reports).
    Replaces /api/sap-queue-report. Reads materials + vendor from the work item
    payload, dispatches refined queries per material (stock_check, recent_sales)
    or once for vendor (vendor_open_pos), and returns stacked refined results.
    Each result is a focused MD04-style snapshot — never a raw data dump."""
    from . import mock_sap, audit
    from .agents.sap_agent import _run_refined_query

    kind = (req.get("kind") or "").strip()
    if kind not in ("stock_check", "recent_sales", "vendor_open_pos"):
        raise HTTPException(400, f"Unknown refined query kind: {kind}")

    item_id = req.get("item_id")
    if not item_id:
        raise HTTPException(400, "Missing item_id")

    item = db.get_work_item(item_id)
    if not item:
        raise HTTPException(404, f"Work item {item_id} not found")
    payload = item.get("payload") or {}

    # ---- Resolve materials list + vendor from the work item ----
    materials: list[dict] = []   # list of {material_id_or_description, label}
    vendor_ref: str | None = None
    exclude_po: str = ""

    # Direct fields on price-update / PO-date / etc. payloads
    if payload.get("material_id"):
        materials.append({
            "ref": payload["material_id"],
            "label": payload.get("description") or payload["material_id"],
        })
    if payload.get("vendor_id"):
        vendor_ref = payload["vendor_id"]
    elif payload.get("vendor_name"):
        vendor_ref = payload["vendor_name"]

    # PR payload: items[] with material_id and/or material_text
    for it in (payload.get("items") or []):
        ref = it.get("material_id") or it.get("material_text") or it.get("description")
        if not ref:
            continue
        materials.append({
            "ref": ref,
            "label": it.get("material_text") or it.get("description") or ref,
        })
        if not vendor_ref and it.get("vendor_id"):
            vendor_ref = it["vendor_id"]

    # PO-date payload: resolve materials + vendor from the PO
    if payload.get("po_id"):
        exclude_po = payload["po_id"]
        po = mock_sap.lookup_purchase_order(payload["po_id"])
        if isinstance(po, dict) and "line_items" in po:
            if not vendor_ref:
                vendor_ref = po.get("vendor_id") or po.get("vendor_name")
            for li in po["line_items"]:
                mid = li.get("material_id")
                if mid and not any(m["ref"] == mid for m in materials):
                    materials.append({
                        "ref": mid,
                        "label": li.get("description") or li.get("short_text") or mid,
                    })
        elif isinstance(po, list) and po:
            if not vendor_ref:
                vendor_ref = po[0].get("supplier_id")
            for ln in po:
                mid = ln.get("material") or ln.get("material_id")
                if mid and not any(m["ref"] == mid for m in materials):
                    materials.append({
                        "ref": mid,
                        "label": ln.get("short_text") or mid,
                    })

    correlation_id = f"sap-q-refined-{item_id}"
    audit.log_event(correlation_id, "sap_agent", "pre_approval_refined",
                    {"kind": kind,
                     "materials_count": len(materials),
                     "vendor_ref": vendor_ref or "",
                     "item_id": item_id},
                    case_id=item.get("case_id"))

    # ---- Dispatch refined queries ----
    results = []
    if kind == "vendor_open_pos":
        if not vendor_ref:
            return {"results": [],
                    "note": "No vendor on this work item. Refined vendor queries need a vendor reference."}
        r = _run_refined_query("vendor_open_pos", {
            "vendor_name_or_id": vendor_ref,
            "exclude_po": exclude_po,
        })
        r["subject_label"] = f"Vendor: {vendor_ref}"
        results.append(r)

    elif kind == "stock_check":
        if not materials:
            return {"results": [],
                    "note": "No materials on this work item to check stock for."}
        for m in materials:
            r = _run_refined_query("stock_check", {"material_id_or_description": m["ref"]})
            r["subject_label"] = f"Material: {m['label']}"
            results.append(r)

    elif kind == "recent_sales":
        if not materials:
            return {"results": [],
                    "note": "No materials on this work item to check recent sales for."}
        for m in materials:
            r = _run_refined_query("recent_sales", {
                "material_id_or_description": m["ref"],
                "days_back": 90,
            })
            r["subject_label"] = f"Material: {m['label']}"
            results.append(r)

    return {"kind": kind, "results": results}


@app.post("/api/sap-queue-report")
def api_sap_queue_report(req: dict):
    """Run a structured report against a SAP-queue item, with filters
    auto-populated from the work item's payload (material / vendor / etc.).
    Used by the SAP queue 'Run report' panel for pre-approval verification."""
    from . import mock_sap, audit
    transaction_code = (req.get("transaction_code") or "").upper()
    if transaction_code not in mock_sap.REPORT_CATALOGUE:
        raise HTTPException(400, f"Unknown transaction code: {transaction_code}")
    item_id = req.get("item_id")
    if not item_id:
        raise HTTPException(400, "Missing item_id")

    item = db.get_work_item(item_id)
    if not item:
        raise HTTPException(404, f"Work item {item_id} not found")
    payload = item.get("payload") or {}

    # Build auto-populated filters from the work item payload
    filters: dict = {}
    if transaction_code == "ME2N60":
        # PO history — show open POs against the same vendor
        if payload.get("vendor_id"):
            filters["vendor_filter"] = payload["vendor_id"]
        if payload.get("material_id"):
            filters["material_filter"] = payload["material_id"]
        elif payload.get("items"):
            first = payload["items"][0] if payload["items"] else {}
            mid = first.get("material_id")
            if mid:
                filters["material_filter"] = mid
        filters.setdefault("status_filter", "open")
    elif transaction_code == "MB420":
        # Stock — for the same material
        if payload.get("material_id"):
            filters["material_filter"] = payload["material_id"]
        elif payload.get("items"):
            first = payload["items"][0] if payload["items"] else {}
            mid = first.get("material_id")
            if mid:
                filters["material_filter"] = mid
    elif transaction_code == "VA03":
        # Sales orders — for the same material (e.g. is the material being sold elsewhere?)
        if payload.get("material_id"):
            filters["material_filter"] = payload["material_id"]
        elif payload.get("items"):
            first = payload["items"][0] if payload["items"] else {}
            mid = first.get("material_id")
            if mid:
                filters["material_filter"] = mid

    # Allow caller-supplied filter overrides (e.g. user adjusted before re-running)
    overrides = req.get("filters") or {}
    filters.update({k: v for k, v in overrides.items() if v not in (None, "")})

    correlation_id = f"sap-q-{item_id}"
    audit.log_event(correlation_id, "sap_agent", "pre_approval_report",
                    {"transaction": transaction_code, "filters": filters,
                     "item_id": item_id}, case_id=item.get("case_id"))
    result = mock_sap.run_report(transaction_code, filters)
    result["filters_applied"] = filters
    return result


@app.post("/api/download-report")
def api_download_report(req: dict):
    """Generate a self-contained HTML file of a report for download.
    Still useful from the SAP queue for taking an offline copy of evidence."""
    from datetime import datetime
    from fastapi.responses import HTMLResponse as FRHTMLResponse
    from . import mock_sap
    transaction_code = req.get("transaction_code", "").upper()
    if transaction_code not in mock_sap.REPORT_CATALOGUE:
        raise HTTPException(400, f"Unknown transaction code: {transaction_code}")
    filters = req.get("filters", {}) or {}
    result = mock_sap.run_report(transaction_code, filters)

    cols = result["columns"]
    rows = result["rows"]
    title = result["title"]
    thead = "".join(f"<th>{label}</th>" for _, label in cols)
    body_rows = []
    for row in rows:
        cells = "".join(f"<td>{_escape_cell(row.get(key, ''))}</td>" for key, _ in cols)
        body_rows.append(f"<tr>{cells}</tr>")
    tbody = "\n".join(body_rows)
    filter_summary = ", ".join(f"{k}={v}" for k, v in filters.items() if v) or "none"

    html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>{transaction_code} — {title}</title>
  <style>
    body {{ font-family: 'IBM Plex Mono', 'Courier New', monospace; font-size: 13px;
            background: #f4ede0; color: #1a1410; padding: 24px; margin: 0; }}
    h1 {{ font-family: Georgia, 'Times New Roman', serif; font-size: 28px;
         font-weight: 600; margin: 0 0 4px; letter-spacing: -0.02em; }}
    .meta {{ font-size: 11px; color: #8a7c6a; margin-bottom: 16px;
            text-transform: uppercase; letter-spacing: 0.13em; }}
    table {{ width: 100%; border-collapse: collapse; background: #fff;
             font-size: 12px; }}
    th, td {{ padding: 6px 10px; text-align: left;
              border-bottom: 1px solid #d8cdb6; vertical-align: top; }}
    th {{ background: #ece3d2; font-size: 10px; font-weight: 600;
          text-transform: uppercase; letter-spacing: 0.1em;
          color: #4a3f33; border-bottom: 2px solid #1a1410;
          white-space: nowrap; }}
    tr:hover td {{ background: #f9f4e8; }}
    .footer {{ margin-top: 16px; font-size: 11px; color: #8a7c6a;
              text-transform: uppercase; letter-spacing: 0.13em; }}
  </style>
</head>
<body>
  <h1>{transaction_code} — {title}</h1>
  <div class="meta">Generated {datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")} ·
       Filters: {filter_summary} · {len(rows)} rows</div>
  <table>
    <thead><tr>{thead}</tr></thead>
    <tbody>{tbody}</tbody>
  </table>
  <div class="footer">Generated by The Approval Hub — standalone export, no live data link.</div>
</body>
</html>"""
    headers = {"Content-Disposition": f'attachment; filename="{transaction_code}_report.html"'}
    return FRHTMLResponse(content=html, headers=headers)


def _escape_cell(value) -> str:
    if value is None or value == "":
        return "&mdash;"
    s = str(value)
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


@app.get("/api/verify-chain")
def api_verify_chain(case_id: str | None = None):
    from . import audit
    return audit.verify_chain(correlation_id=None) if not case_id else audit.verify_chain()
