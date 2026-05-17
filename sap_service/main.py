"""
Mock SAP — standalone FastAPI service.

Runs on port 8001 (separate from the hub on 8000). The hub talks to this
over HTTP, so the SAP boundary is a real network call. Audit log captures
every interaction.

Run with:
    cd sap_service
    uvicorn sap_service.main:app --reload --port 8001

Or from the project root:
    uvicorn sap_service.main:app --reload --port 8001

The service uses the SAME data generator (app.sap_data) the hub used in v2.3,
so material IDs, vendor IDs, etc. line up exactly with the hub's expectations.
The data is regenerated from the deterministic seed on startup.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Optional

from fastapi import FastAPI, HTTPException, Header, Request, Depends, Form, Cookie
from fastapi.responses import JSONResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

# Make the data generator importable when running from project root or from
# inside sap_service/. Both should work.
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from app import sap_data
from app.sap_data import DATA, MATERIAL_GROUPS, PLANTS, STORAGE_LOCATIONS, PRICING_TIERS

# ============================================================
# Auth — shared secret between hub and SAP
# ============================================================

# Hub sets this in env; SAP service reads it. Default for local dev.
HUB_TOKEN = os.environ.get("SAP_HUB_TOKEN", "demo-shared-secret-change-me")

# Trace data version so the hub can see what generation it's talking to
DATA_VERSION = "20260509"  # matches the seed in sap_data


def require_auth(x_hub_token: Optional[str] = Header(None)):
    """Verify the hub-side shared secret. Returns the trace token on success."""
    if x_hub_token != HUB_TOKEN:
        raise HTTPException(status_code=401, detail={
            "error": "unauthorized",
            "message": "Missing or invalid X-Hub-Token header.",
        })
    return x_hub_token


# ============================================================
# In-memory write document log (mock SAP's record of what was posted)
# ============================================================

_doc_counter = 1000
_documents: list[dict] = []  # most recent first
# v2.15 — hub-created sales orders (for VA03 lookup + draft enrichment)
_LEGACY_SALES_ORDERS: dict[str, dict] = {}
_so_counter = 4500280  # next SO number to issue (4500285 onwards)
_po_new_counter = 7900  # v2.20 — counter for newly-created POs (separate from seed PO range)
_NEW_POS: dict[str, dict] = {}  # v2.20 — newly-issued POs from hub writes (separate from seed PO range)


# ============================================================
# Helper: convert Decimals to str for JSON
# ============================================================

def _to_jsonable(obj):
    """Walk a structure and convert Decimal → str for JSON serialisation."""
    if isinstance(obj, dict):
        return {k: _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_to_jsonable(x) for x in obj]
    if isinstance(obj, Decimal):
        return str(obj)
    return obj


# ============================================================
# FastAPI app
# ============================================================

app = FastAPI(
    title="Mock SAP Service",
    description="Standalone mock SAP. Hub talks to this over HTTP.",
    version="2.4.0",
)


@app.on_event("startup")
async def _startup():
    print(f"[mock-sap] starting up on port 8001")
    print(f"[mock-sap] data version: {DATA_VERSION}")
    print(f"[mock-sap] materials: {len(DATA.materials)}, vendors: {len(DATA.vendors)}, "
          f"customers: {len(DATA.customers)}")
    print(f"[mock-sap] purchase orders: {len(DATA.purchase_orders)}, "
          f"sales orders: {len(DATA.sales_orders)}, deliveries: {len(DATA.deliveries)}")
    print(f"[mock-sap] auth token: {'set via SAP_HUB_TOKEN' if os.environ.get('SAP_HUB_TOKEN') else 'using default (set SAP_HUB_TOKEN to change)'}")


@app.get("/health")
async def health():
    """Health probe — no auth required so the hub can see if SAP is reachable."""
    return {
        "ok": True,
        "data_version": DATA_VERSION,
        "materials": len(DATA.materials),
        "vendors": len(DATA.vendors),
        "customers": len(DATA.customers),
        "documents_posted": len(_documents),
        "uptime_started_at": _START_TIME.isoformat(),
    }


_START_TIME = datetime.utcnow()


# ============================================================
# Master data reads — IMPORTANT: literal-path routes (search, by-description,
# by-name) MUST come before {id}-style routes, otherwise FastAPI's first-match
# route resolver routes them to the path-variable handler.
# ============================================================

@app.get("/api/material/search")
async def search_materials(
    q: Optional[str] = None,
    type: Optional[str] = None,
    group: Optional[str] = None,
    limit: int = 50,
    _: str = Depends(require_auth),
):
    """Free-text + type + group filter over material master."""
    rows = []
    q_lower = (q or "").lower().strip()
    for mat_id, m in DATA.materials.items():
        if q_lower and q_lower not in mat_id.lower() and q_lower not in m["description"].lower():
            continue
        if type and m["material_type"] != type:
            continue
        if group and m["material_group"] != group:
            continue
        rows.append({
            "material_id": mat_id,
            "description": m["description"],
            "material_type": m["material_type"],
            "material_group": m["material_group"],
            "material_group_desc": MATERIAL_GROUPS.get(m["material_group"], ""),
            "standard_cost": str(m["standard_cost"]),
            "list_price": str(m["list_price"]) if m["list_price"] else None,
            "currency": m["currency"],
            "salable": m["salable"],
        })
        if len(rows) >= limit:
            break
    return {"row_count": len(rows), "rows": rows, "query": {"q": q, "type": type, "group": group}}


@app.get("/api/material/by-description")
async def lookup_material_by_description(
    description: str,
    _: str = Depends(require_auth),
):
    """Fuzzy lookup of a material by description text."""
    desc_lower = description.lower()
    for mat_id, m in DATA.materials.items():
        if desc_lower in m["description"].lower() or m["description"].lower() in desc_lower:
            return _to_jsonable(m)
    words = [w for w in desc_lower.split() if len(w) >= 4]
    for mat_id, m in DATA.materials.items():
        m_desc_lower = m["description"].lower()
        if any(w in m_desc_lower for w in words):
            return _to_jsonable(m)
    for mat_id, m in _LEGACY_MATERIALS.items():
        if desc_lower in m["description"].lower() or m["description"].lower() in desc_lower:
            return _to_jsonable(m)
    for mat_id, m in _LEGACY_MATERIALS.items():
        m_desc_lower = m["description"].lower()
        if any(w in m_desc_lower for w in words):
            return _to_jsonable(m)
    raise HTTPException(status_code=404, detail={
        "error": "not_found",
        "message": f"No material matched description '{description}'.",
    })


@app.get("/api/vendor/by-name")
async def lookup_vendor_by_name(
    name: str,
    _: str = Depends(require_auth),
):
    """Fuzzy vendor lookup by name."""
    name_lower = name.lower()
    for vid, v in DATA.vendors.items():
        v_name_lower = v["name"].lower()
        if name_lower in v_name_lower or v_name_lower in name_lower:
            return _to_jsonable(v)
    words = [w for w in name_lower.split() if len(w) >= 4 and w not in ("ltd", "inc", "corp")]
    for vid, v in DATA.vendors.items():
        v_name_lower = v["name"].lower()
        if any(w in v_name_lower for w in words):
            return _to_jsonable(v)
    raise HTTPException(status_code=404, detail={
        "error": "not_found",
        "message": f"No vendor matched name '{name}'.",
    })


# ----- {id}-based reads (must come AFTER the literal-path ones) -----

@app.get("/api/material/{material_id}")
async def get_material(material_id: str, _: str = Depends(require_auth)):
    m = DATA.materials.get(material_id)
    if not m:
        m = _LEGACY_MATERIALS.get(material_id)
    if not m:
        raise HTTPException(status_code=404, detail={
            "error": "not_found",
            "message": f"Material {material_id} not in master."
        })
    return _to_jsonable(m)


@app.get("/api/vendor/{vendor_id}")
async def get_vendor(vendor_id: str, _: str = Depends(require_auth)):
    v = DATA.vendors.get(vendor_id.upper())
    if not v:
        raise HTTPException(status_code=404, detail={
            "error": "not_found",
            "message": f"Vendor {vendor_id} not in master."
        })
    return _to_jsonable(v)


@app.get("/api/customer/{customer_id}")
async def get_customer(customer_id: str, _: str = Depends(require_auth)):
    c = DATA.customers.get(customer_id.upper())
    if not c:
        raise HTTPException(status_code=404, detail={
            "error": "not_found",
            "message": f"Customer {customer_id} not in master."
        })
    return _to_jsonable(c)


@app.get("/api/sales-order/{so_id}")
async def get_sales_order(so_id: str, _: str = Depends(require_auth)):
    """v2.16 — fetch a hub-created sales order back."""
    so = _LEGACY_SALES_ORDERS.get(so_id.upper())
    if not so:
        raise HTTPException(status_code=404, detail={
            "error": "not_found",
            "message": f"Sales order {so_id} not found."
        })
    return _to_jsonable(so)


@app.get("/api/purchase-order/{po_id}")
async def get_purchase_order(po_id: str, _: str = Depends(require_auth)):
    # v2.20 — newly-created POs from the hub live in _NEW_POS
    if po_id.upper() in _NEW_POS:
        return _to_jsonable(_NEW_POS[po_id.upper()])
    po_lines = [p for p in DATA.purchase_orders if p["purchasing_document"] == po_id.upper()]
    if not po_lines:
        # Check legacy
        if po_id.upper() in _LEGACY_PURCHASE_ORDERS:
            return _to_jsonable(_LEGACY_PURCHASE_ORDERS[po_id.upper()])
        raise HTTPException(status_code=404, detail={
            "error": "not_found",
            "message": f"PO {po_id} not found.",
        })

    first = po_lines[0]
    return _to_jsonable({
        "po_id": first["purchasing_document"],
        "vendor_id": first["supplier_id"],
        "vendor_name": first["supplier_name"],
        "status": first["status"],
        "currency": first["currency"],
        "line_items": [{
            "line_no": int(line["item"]),
            "material_id": line["material"],
            "description": line["short_text"],
            "quantity": line["order_quantity"],
            "unit_price": str(line["net_price"]),
            "line_total": str(line["net_order_value"]),
            "delivery_date": line["delivery_date"],
            "delivery_status": "PENDING" if line["still_to_deliver_qty"] > 0 else "COMPLETE",
        } for line in po_lines],
        "total_value": str(sum(Decimal(str(li["net_order_value"])) for li in po_lines)),
    })


# ============================================================
# Pricing
# ============================================================

@app.get("/api/material/{material_id}/pricing/{year}")
async def get_pricing(material_id: str, year: str, _: str = Depends(require_auth)):
    """Look up pricing for a material in a given year."""
    m = DATA.materials.get(material_id) or _LEGACY_MATERIALS.get(material_id)
    if not m:
        raise HTTPException(status_code=404, detail={
            "error": "not_found",
            "message": f"Material {material_id} not found.",
        })
    pricing = m.get("pricing", {})
    record = pricing.get(str(year))
    if not record:
        # Construct a default pricing record from list_price
        list_price = m.get("list_price")
        if list_price:
            return {
                "price": str(list_price),
                "currency": m.get("currency", "AUD"),
                "valid_from": f"{year}-01-01",
                "valid_to": f"{year}-12-31",
            }
        raise HTTPException(status_code=404, detail={
            "error": "not_found",
            "message": f"No pricing for {material_id} in year {year}.",
        })
    return _to_jsonable(record)


# ============================================================
# Reports — the 5 transactions
# ============================================================

class ReportRequest(BaseModel):
    filters: dict = {}


@app.post("/api/report/{transaction_code}")
async def run_report(transaction_code: str, req: ReportRequest, _: str = Depends(require_auth)):
    """Run one of MD04/VL06G/VA03/ME2N60/MB420 with the given filters."""
    code = transaction_code.upper()
    runner = _REPORT_RUNNERS.get(code)
    if not runner:
        raise HTTPException(status_code=400, detail={
            "error": "unknown_transaction",
            "message": f"Unknown transaction code: {transaction_code}",
            "available": list(_REPORT_RUNNERS.keys()),
        })
    result = runner(**(req.filters or {}))
    return _to_jsonable(result)


# ============================================================
# Writes
# ============================================================

class WriteRequest(BaseModel):
    correlation_id: str
    payload: dict


class POUpdateRequest(BaseModel):
    correlation_id: str
    po_id: str
    line_no: int | None = None        # single-line legacy form
    line_nos: list[int] | None = None # v2.10: multi-line form
    new_date: str
    reason: str


class POLineAmendmentRequest(BaseModel):
    """v2.24 — Supplier amendment: patch unit_price and/or delivery_date on
    a specific PO line identified by material_id. Used when a supplier emails
    confirming a price increase + lead-time delay on an existing PO."""
    correlation_id: str
    po_id: str
    material_id: str
    new_unit_price: str | None = None
    new_delivery_date: str | None = None
    reason: str = ""


class PriceUpdateRequest(BaseModel):
    correlation_id: str
    material_id: str
    new_price: str
    currency: str
    valid_from: str
    reason: str


class SalesOrderCreateRequest(BaseModel):
    """v2.15 — create a sales order on behalf of a customer."""
    correlation_id: str
    customer_id: str
    customer_name: str = ""
    items: list[dict]            # [{material_id, description, quantity, unit_price, currency}]
    requested_delivery_date: str = ""
    promised_dispatch_date: str = ""  # may differ if back-ordered
    customer_po_reference: str = ""
    notes: str = ""


class PurchaseOrderCreateRequest(BaseModel):
    """v2.20 — create a real PO directly (vendor-grouped, raised from a SO
    fulfilment plan's orphan materials)."""
    correlation_id: str
    vendor_id: str
    vendor_name: str = ""
    materials: list[dict]        # [{material_id, description, quantity, unit_price?}]
    linked_so_id: str = ""       # source SO that drove this PO
    reason: str = ""


@app.post("/api/write/purchase-requisition")
async def write_pr(req: WriteRequest, _: str = Depends(require_auth)):
    global _doc_counter
    _doc_counter += 1
    doc_id = f"PR{_doc_counter:08d}"
    created_at = datetime.utcnow().isoformat()
    _documents.insert(0, {
        "doc_id": doc_id, "doc_type": "PURCHASE_REQUISITION",
        "status": "PENDING_RELEASE", "created_at": created_at,
        "correlation_id": req.correlation_id, "payload": req.payload,
    })
    return {
        "success": True,
        "document_id": doc_id,
        "status": "PENDING_RELEASE",
        "created_at": created_at,
        "message": f"Purchase requisition {doc_id} created.",
    }


@app.post("/api/write/po-date-update")
async def write_po_date(req: POUpdateRequest, _: str = Depends(require_auth)):
    """Update delivery date on one or more lines of a PO.

    Accepts either `line_no` (single) or `line_nos` (list). Returns a result
    listing each line touched and its old/new date.

    Mutates `_LEGACY_PURCHASE_ORDERS` or `DATA.purchase_orders` in place so
    subsequent MD04 / ME2N60 reads reflect the new dates.
    """
    target_lines: list[int] = []
    if req.line_nos:
        target_lines = list(req.line_nos)
    elif req.line_no is not None:
        target_lines = [req.line_no]
    else:
        raise HTTPException(status_code=400, detail={
            "error": "bad_request",
            "message": "Must supply line_no or line_nos.",
        })

    updates: list[dict] = []

    # Legacy PO path (e.g. PO00007821 — used for the Premium Motor Co. demo)
    if req.po_id.upper() in _LEGACY_PURCHASE_ORDERS:
        po = _LEGACY_PURCHASE_ORDERS[req.po_id.upper()]
        # If line_nos is empty BUT the caller didn't pass a list, treat as
        # "update all lines" for the friendliest demo behaviour.
        if not target_lines:
            target_lines = [li["line_no"] for li in po["line_items"]]
        for line_no in target_lines:
            line = next((li for li in po["line_items"]
                         if li["line_no"] == line_no), None)
            if not line:
                continue
            old = line["delivery_date"]
            line["delivery_date"] = req.new_date
            updates.append({"line_no": line_no,
                             "old_date": old, "new_date": req.new_date})
    else:
        # Generated PO path
        po_lines = [p for p in DATA.purchase_orders
                    if p["purchasing_document"] == req.po_id.upper()]
        if not po_lines:
            raise HTTPException(status_code=404, detail={
                "error": "not_found",
                "message": f"PO {req.po_id} not found.",
            })
        for line_no in target_lines:
            line = next((p for p in po_lines
                         if int(p["item"]) == line_no), None)
            if not line:
                continue
            old = line["delivery_date"]
            line["delivery_date"] = req.new_date
            updates.append({"line_no": line_no,
                             "old_date": old, "new_date": req.new_date})

    if not updates:
        raise HTTPException(status_code=404, detail={
            "error": "not_found",
            "message": f"No matching lines updated on {req.po_id}.",
        })

    created_at = datetime.utcnow().isoformat()
    lines_str = "/".join(str(u["line_no"]) for u in updates)
    _documents.insert(0, {
        "doc_id": f"CHG-{req.po_id}-L{lines_str}-{int(datetime.utcnow().timestamp())}",
        "doc_type": "PO_DATE_UPDATE", "status": "POSTED", "created_at": created_at,
        "correlation_id": req.correlation_id,
        "payload": {"po_id": req.po_id, "updates": updates,
                    "new_date": req.new_date, "reason": req.reason},
    })
    return {
        "success": True,
        "document_id": f"{req.po_id}-L{lines_str}",
        "status": "POSTED",
        "updates": updates,
        "message": (f"PO {req.po_id} updated on {len(updates)} line(s): "
                    f"{lines_str} → {req.new_date}."),
    }


@app.post("/api/write/po-line-amendment")
async def write_po_line_amendment(req: POLineAmendmentRequest, _: str = Depends(require_auth)):
    """v2.24 — Supplier amendment to a specific PO line. Patches unit_price
    and/or delivery_date on the line matching the given material_id. Mutates
    `_LEGACY_PURCHASE_ORDERS` or `DATA.purchase_orders` so subsequent reads
    (ME23N, etc.) show the agreed terms."""
    po_id_upper = req.po_id.upper()
    updates: list[dict] = []

    # Legacy PO path
    if po_id_upper in _LEGACY_PURCHASE_ORDERS:
        po = _LEGACY_PURCHASE_ORDERS[po_id_upper]
        for line in po.get("line_items", []):
            if line.get("material_id") == req.material_id:
                old_price = line.get("unit_price")
                old_date = line.get("delivery_date")
                if req.new_unit_price is not None:
                    line["unit_price"] = req.new_unit_price
                    # Recompute line_total
                    try:
                        qty = int(line.get("quantity", 0) or 0)
                        line["line_total"] = str(qty * Decimal(req.new_unit_price))
                    except Exception:
                        pass
                if req.new_delivery_date:
                    line["delivery_date"] = req.new_delivery_date
                updates.append({
                    "line_no": line.get("line_no"),
                    "material_id": req.material_id,
                    "old_unit_price": str(old_price) if old_price is not None else None,
                    "new_unit_price": req.new_unit_price,
                    "old_delivery_date": old_date,
                    "new_delivery_date": req.new_delivery_date,
                })
    else:
        # Generated PO path
        po_lines = [p for p in DATA.purchase_orders
                    if p["purchasing_document"] == po_id_upper
                    and p.get("material_id") == req.material_id]
        for line in po_lines:
            old_price = line.get("unit_price") or line.get("net_price")
            old_date = line.get("delivery_date")
            if req.new_unit_price is not None:
                line["unit_price"] = req.new_unit_price
                line["net_price"] = req.new_unit_price
            if req.new_delivery_date:
                line["delivery_date"] = req.new_delivery_date
            updates.append({
                "line_no": line.get("item"),
                "material_id": req.material_id,
                "old_unit_price": str(old_price) if old_price is not None else None,
                "new_unit_price": req.new_unit_price,
                "old_delivery_date": old_date,
                "new_delivery_date": req.new_delivery_date,
            })

    if not updates:
        raise HTTPException(status_code=404, detail={
            "error": "not_found",
            "message": f"No matching line on PO {req.po_id} for material {req.material_id}.",
        })

    created_at = datetime.utcnow().isoformat()
    _documents.insert(0, {
        "doc_id": f"AMEND-{req.po_id}-{req.material_id}-{int(datetime.utcnow().timestamp())}",
        "doc_type": "PO_LINE_AMENDMENT", "status": "POSTED", "created_at": created_at,
        "correlation_id": req.correlation_id,
        "payload": {"po_id": req.po_id, "material_id": req.material_id,
                    "updates": updates, "reason": req.reason},
    })
    return {
        "success": True,
        "document_id": req.po_id,   # the PO is the document the user references
        "status": "POSTED",
        "po_id": req.po_id,
        "updates": updates,
        "message": (f"PO {req.po_id} line for material {req.material_id} amended: "
                    + (f"price → ${req.new_unit_price}, " if req.new_unit_price else "")
                    + (f"delivery → {req.new_delivery_date}." if req.new_delivery_date else "")),
    }


@app.post("/api/write/sales-order")
async def write_sales_order(req: SalesOrderCreateRequest, _: str = Depends(require_auth)):
    """v2.15 — create a sales order. Issues a new SO number and stores it for
    VA03 lookup. Customer doesn't need to exist in master data; we accept the
    caller's customer_id as authoritative."""
    global _so_counter
    _so_counter += 1
    so_id = f"SO{_so_counter:08d}"
    created_at = datetime.utcnow().isoformat()

    # Enrich items with description from master if material_id resolves
    enriched_items = []
    total_value = Decimal("0")
    for idx, it in enumerate(req.items, start=1):
        mid = (it.get("material_id") or "").strip()
        desc = it.get("description") or ""
        if mid:
            m = DATA.materials.get(mid) or _LEGACY_MATERIALS.get(mid)
            if m and not desc:
                desc = m.get("description", "")
        qty = int(it.get("quantity", 0) or 0)
        price = Decimal(str(it.get("unit_price", 0) or 0))
        line_total = qty * price
        total_value += line_total
        enriched_items.append({
            "line_no": idx * 10,
            "material_id": mid,
            "description": desc or "(no description)",
            "quantity": qty,
            "unit": "EA",
            "unit_price": str(price),
            "line_total": str(line_total),
            "delivery_status": it.get("delivery_status", "OPEN"),
            "back_order": bool(it.get("back_order", False)),
            "promised_date": it.get("promised_date") or req.promised_dispatch_date or req.requested_delivery_date,
        })

    so_record = {
        "so_id": so_id,
        "customer_id": req.customer_id,
        "customer_name": req.customer_name or req.customer_id,
        "doc_date": created_at[:10],
        "doc_type": "OR Standard Order",
        "status": "RELEASED",
        "currency": req.items[0].get("currency", "AUD") if req.items else "AUD",
        "total_value": str(total_value),
        "customer_po_reference": req.customer_po_reference,
        "requested_delivery_date": req.requested_delivery_date,
        "promised_dispatch_date": req.promised_dispatch_date or req.requested_delivery_date,
        "notes": req.notes,
        "line_items": enriched_items,
    }
    _LEGACY_SALES_ORDERS[so_id] = so_record

    _documents.insert(0, {
        "doc_id": so_id, "doc_type": "SALES_ORDER",
        "status": "RELEASED", "created_at": created_at,
        "correlation_id": req.correlation_id, "payload": so_record,
    })
    return {
        "success": True,
        "document_id": so_id,
        "status": "RELEASED",
        "created_at": created_at,
        "total_value": str(total_value),
        "currency": so_record["currency"],
        "line_count": len(enriched_items),
        "promised_dispatch_date": so_record["promised_dispatch_date"],
        "message": f"Sales order {so_id} created for {req.customer_id} — "
                   f"{len(enriched_items)} line(s), total {total_value} {so_record['currency']}.",
    }


@app.post("/api/write/purchase-order")
async def write_purchase_order(req: PurchaseOrderCreateRequest, _: str = Depends(require_auth)):
    """v2.20 — create a real PO. Issues a new PO number and stores it for
    ME23N display. Used when hub's orphan-PO detection triggers PO creation
    from a sales order fulfilment plan."""
    global _po_new_counter
    _po_new_counter += 1
    po_id = f"PO{_po_new_counter:08d}"
    created_at = datetime.utcnow().isoformat()

    # Enrich materials with descriptions + compute prices
    enriched_lines = []
    total_value = Decimal("0")
    earliest_delivery = ""
    longest_lead = 0
    for idx, mat in enumerate(req.materials, start=1):
        mid = (mat.get("material_id") or "").strip()
        desc = mat.get("description") or ""
        # Resolve via master
        m_master = DATA.materials.get(mid) or _LEGACY_MATERIALS.get(mid) if mid else None
        if m_master:
            if not desc:
                desc = m_master.get("description", "")
            lt = int(m_master.get("lead_time_days") or 21)
            longest_lead = max(longest_lead, lt)
            # Use list_price as PO price baseline (procurement-side)
            unit_price = Decimal(str(m_master.get("list_price") or 0))
        else:
            lt = 21
            longest_lead = max(longest_lead, lt)
            unit_price = Decimal(str(mat.get("unit_price") or 0))
        qty = int(mat.get("quantity", 0) or 0)
        line_total = qty * unit_price
        total_value += line_total
        # Per-line delivery date
        delivery_date = (datetime.utcnow().date() + timedelta(days=lt)).isoformat()
        if not earliest_delivery or delivery_date > earliest_delivery:
            earliest_delivery = delivery_date
        enriched_lines.append({
            "line_no": idx * 10,
            "material_id": mid,
            "description": desc or "(no description)",
            "quantity": qty,
            "unit": "EA",
            "unit_price": str(unit_price),
            "line_total": str(line_total),
            "delivery_date": delivery_date,
            "lead_time_days": lt,
        })

    po_record = {
        "po_id": po_id,
        "vendor_id": req.vendor_id,
        "vendor_name": req.vendor_name or req.vendor_id,
        "doc_date": created_at[:10],
        "doc_type": "NB Standard PO",
        "status": "RELEASED",
        "currency": "AUD",
        "total_value": str(total_value),
        "linked_so_id": req.linked_so_id,
        "reason": req.reason,
        "expected_delivery_date": earliest_delivery,
        "line_items": enriched_lines,
    }
    _NEW_POS[po_id] = po_record

    _documents.insert(0, {
        "doc_id": po_id, "doc_type": "PURCHASE_ORDER",
        "status": "RELEASED", "created_at": created_at,
        "correlation_id": req.correlation_id, "payload": po_record,
    })
    return {
        "success": True,
        "document_id": po_id,
        "status": "RELEASED",
        "created_at": created_at,
        "total_value": str(total_value),
        "currency": "AUD",
        "line_count": len(enriched_lines),
        "expected_delivery_date": earliest_delivery,
        "vendor_id": req.vendor_id,
        "vendor_name": po_record["vendor_name"],
        "message": (f"Purchase order {po_id} created for vendor {req.vendor_id} — "
                    f"{len(enriched_lines)} line(s), total {total_value} AUD. "
                    f"Expected delivery {earliest_delivery}."),
    }


class LeadTimeUpdateRequest(BaseModel):
    correlation_id: str
    material_id: str
    new_lead_time_days: int
    reason: str = ""


@app.post("/api/write/material-lead-time")
async def write_material_lead_time(req: LeadTimeUpdateRequest, _: str = Depends(require_auth)):
    """v2.15 — update lead time on a material."""
    m = DATA.materials.get(req.material_id) or _LEGACY_MATERIALS.get(req.material_id)
    if not m:
        raise HTTPException(status_code=404, detail={
            "error": "not_found", "message": f"Material {req.material_id} not found."})
    old = m.get("lead_time_days") or 21
    m["lead_time_days"] = req.new_lead_time_days
    created_at = datetime.utcnow().isoformat()
    _documents.insert(0, {
        "doc_id": f"LT-{req.material_id}-{int(datetime.utcnow().timestamp())}",
        "doc_type": "LEAD_TIME_UPDATE", "status": "POSTED", "created_at": created_at,
        "correlation_id": req.correlation_id,
        "payload": {"material_id": req.material_id,
                    "old_lead_time_days": old, "new_lead_time_days": req.new_lead_time_days,
                    "reason": req.reason},
    })
    return {
        "success": True,
        "document_id": f"LT-{req.material_id}",
        "status": "POSTED",
        "old_lead_time_days": old,
        "new_lead_time_days": req.new_lead_time_days,
        "message": f"Lead time on {req.material_id} updated from {old} → {req.new_lead_time_days} days.",
    }


@app.post("/api/write/material-price")
async def write_material_price(req: PriceUpdateRequest, _: str = Depends(require_auth)):
    m = DATA.materials.get(req.material_id) or _LEGACY_MATERIALS.get(req.material_id)
    if not m:
        raise HTTPException(status_code=404, detail={
            "error": "not_found",
            "message": f"Material {req.material_id} not found.",
        })
    year = req.valid_from[:4] if req.valid_from else str(datetime.utcnow().year)
    pricing = m.setdefault("pricing", {})
    old = pricing.get(year, {}).get("price")
    new_price_dec = Decimal(req.new_price)
    pricing[year] = {
        "price": new_price_dec,
        "currency": req.currency,
        "valid_from": req.valid_from or f"{year}-01-01",
        "valid_to": f"{year}-12-31",
    }
    # Also update list_price so MD04 / ME23N / material_detail show the new
    # price immediately — otherwise the year-specific pricing dict is updated
    # but the visible field stays the same and the reviewer doesn't see the
    # effect of their approval.
    old_list = m.get("list_price")
    m["list_price"] = new_price_dec

    created_at = datetime.utcnow().isoformat()
    _documents.insert(0, {
        "doc_id": f"PRICE-{req.material_id}-{year}-{int(datetime.utcnow().timestamp())}",
        "doc_type": "PRICE_UPDATE", "status": "POSTED", "created_at": created_at,
        "correlation_id": req.correlation_id,
        "payload": {"material_id": req.material_id,
                    "old_price": str(old) if old else (str(old_list) if old_list else None),
                    "new_price": req.new_price, "year": year, "reason": req.reason},
    })
    return {
        "success": True,
        "document_id": f"PRICE-{req.material_id}-{year}",
        "status": "POSTED",
        "old_price": str(old) if old else (str(old_list) if old_list else None),
        "new_price": req.new_price,
        "message": f"Price for {req.material_id} updated to {req.new_price} {req.currency} for {year}.",
    }


@app.get("/api/documents")
async def list_documents(limit: int = 50, _: str = Depends(require_auth)):
    return {"documents": _documents[:limit], "total": len(_documents)}


@app.post("/api/reset")
async def api_reset(_: str = Depends(require_auth)):
    """Reset SAP-side dynamic state — legacy PO dates, posted documents,
    and any mutated material prices — so the demo can be re-run cleanly.
    """
    from app import sap_data as _sap_data
    global _documents, _so_counter
    _documents = []
    _LEGACY_SALES_ORDERS.clear()
    _so_counter = 4500280
    # Reset the legacy PO line delivery dates
    if "PO00007821" in _LEGACY_PURCHASE_ORDERS:
        for li in _LEGACY_PURCHASE_ORDERS["PO00007821"]["line_items"]:
            li["delivery_date"] = "2026-04-15"
    # Reset the legacy material list_prices (mutated by approved price updates)
    legacy_defaults = {
        "30000901": Decimal("799"),
        "30000902": Decimal("169"),
        "30000903": Decimal("542"),
        "30000904": Decimal("325"),
        "30000905": Decimal("52"),
    }
    for mid, default_price in legacy_defaults.items():
        if mid in _LEGACY_MATERIALS:
            _LEGACY_MATERIALS[mid]["list_price"] = default_price
    # Regenerate the deterministic data to restore any mutated list_prices
    # on generated materials (e.g. Industrial Frame 1800mm price updates).
    fresh = _sap_data.regenerate()
    DATA.materials.clear(); DATA.materials.update(fresh.materials)
    DATA.vendors.clear(); DATA.vendors.update(fresh.vendors)
    DATA.customers.clear(); DATA.customers.update(fresh.customers)
    DATA.boms.clear(); DATA.boms.update(fresh.boms)
    DATA.stock.clear(); DATA.stock.extend(fresh.stock)
    DATA.sales_orders.clear(); DATA.sales_orders.extend(fresh.sales_orders)
    DATA.deliveries.clear(); DATA.deliveries.extend(fresh.deliveries)
    DATA.purchase_orders.clear(); DATA.purchase_orders.extend(fresh.purchase_orders)
    return {"ok": True, "message": "SAP demo state reset."}


# ============================================================
# Bulk-fetch endpoints — used by the hub's analytical report engine.
# Returns combined data sets the hub joins/computes on. The LLM is never
# in this path; these are pure data plumbing.
# ============================================================

@app.get("/api/bulk/vendors-and-pos")
async def bulk_vendors_and_pos(_: str = Depends(require_auth)):
    """Vendor master + all POs. Used for vendor scorecard report."""
    return _to_jsonable({
        "vendors": list(DATA.vendors.values()),
        "purchase_orders": DATA.purchase_orders,
    })


@app.get("/api/bulk/stock-and-sales")
async def bulk_stock_and_sales(days_back: int = 90, _: str = Depends(require_auth)):
    """Materials + stock + recent sales orders. Used for slow-moving stock report."""
    from datetime import date as _date, timedelta as _td
    cutoff = (_date(2026, 5, 9) - _td(days=days_back)).isoformat()
    recent_sos = [s for s in DATA.sales_orders if s["document_date"] >= cutoff]
    return _to_jsonable({
        "materials": list(DATA.materials.values()),
        "stock": DATA.stock,
        "recent_sales_orders": recent_sos,
        "cutoff_date": cutoff,
    })


@app.get("/api/bulk/open-pos")
async def bulk_open_pos(_: str = Depends(require_auth)):
    """All POs with still_to_deliver > 0. For open commitment summary."""
    open_pos = [p for p in DATA.purchase_orders if p["still_to_deliver_qty"] > 0]
    return _to_jsonable({
        "purchase_orders": open_pos,
        "vendors": list(DATA.vendors.values()),
    })


@app.get("/api/bulk/customers")
async def bulk_customers(_: str = Depends(require_auth)):
    """All customers. Used by KYC compliance checks and reports."""
    return _to_jsonable({"customers": list(DATA.customers.values())})


# ============================================================
@app.get("/api/reports/catalogue")
async def reports_catalogue(_: str = Depends(require_auth)):
    return {
        "reports": [
            {"code": "MD04",   "name": "Material Search",        "description": "Browse materials with stock summary"},
            {"code": "VL06G",  "name": "Outbound Deliveries",    "description": "In-transit deliveries monitor"},
            {"code": "VA03",   "name": "Sales Order List",       "description": "Sales orders with delivery status"},
            {"code": "ME2N60", "name": "Purchase Order History", "description": "POs with open/delivered/invoiced status"},
            {"code": "MB420",  "name": "Stock on Hand",          "description": "Material stock by plant + storage location"},
        ]
    }


# ============================================================
# Web UI — visually distinct from the hub. Mounted alongside the JSON API.
# ============================================================

import secrets

_SAP_SERVICE_DIR = os.path.dirname(os.path.abspath(__file__))
templates = Jinja2Templates(directory=os.path.join(_SAP_SERVICE_DIR, "templates"))
app.mount("/static", StaticFiles(directory=os.path.join(_SAP_SERVICE_DIR, "static")), name="static")

# In-memory session store. Demo-only; restart wipes sessions. That's the
# correct behaviour — auth is a demo prop, not a real security boundary.
_SESSIONS: dict[str, str] = {}  # session_id → username


def _current_user(sap_session: Optional[str] = Cookie(None)) -> Optional[str]:
    if not sap_session:
        return None
    return _SESSIONS.get(sap_session)


def _require_session(sap_session: Optional[str] = Cookie(None)):
    """For UI routes — redirect to /login if not authenticated."""
    user = _current_user(sap_session)
    if not user:
        return None
    return user


def _ui_context(user: Optional[str], extra: Optional[dict] = None) -> dict:
    """Context shared by all SAP UI templates."""
    return {
        "session_user": user,
        "data_version": DATA_VERSION,
        "catalogue": {
            "MD04":   {"name": "Stock / Requirements List", "description": "Stock on hand + inbound POs + customer orders for one material"},
            "ME23N":  {"name": "Display Purchase Order",    "description": "Open a single PO — header + line items"},
            "ME2N60": {"name": "Purchase Order History",    "description": "POs with open/delivered/invoiced status"},
            "VL06G":  {"name": "Outbound Deliveries",       "description": "In-transit deliveries monitor"},
            "VA03":   {"name": "Sales Order List",          "description": "Sales orders with delivery status"},
            "MB420":  {"name": "Stock on Hand",             "description": "Material stock by plant + storage location"},
        },
        **(extra or {}),
    }


# --- Root + login flow ---

@app.get("/", response_class=HTMLResponse)
async def root():
    return RedirectResponse(url="/app", status_code=302)


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, sap_session: Optional[str] = Cookie(None)):
    user = _current_user(sap_session)
    if user:
        return RedirectResponse(url="/app", status_code=302)
    return templates.TemplateResponse(request, "login.html",
                                      _ui_context(None, {"error": None, "title": None,
                                                          "transaction_code": None, "active": "login"}))


@app.post("/login")
async def login_submit(request: Request,
                        username: str = Form(default=""),
                        password: str = Form(default=""),
                        client: str = Form(default="100"),
                        language: str = Form(default="EN")):
    # Demo-mode auth: any non-empty username + password works.
    if not username.strip() or not password.strip():
        return templates.TemplateResponse(request, "login.html",
                                          _ui_context(None, {"error": "Enter username and password.",
                                                              "title": None, "transaction_code": None, "active": "login"}))
    sid = secrets.token_urlsafe(24)
    _SESSIONS[sid] = username.strip().upper()
    response = RedirectResponse(url="/app", status_code=302)
    response.set_cookie("sap_session", sid, httponly=True, samesite="lax", max_age=3600)
    return response


@app.get("/logout")
async def logout(sap_session: Optional[str] = Cookie(None)):
    if sap_session and sap_session in _SESSIONS:
        del _SESSIONS[sap_session]
    response = RedirectResponse(url="/login", status_code=302)
    response.delete_cookie("sap_session")
    return response


# --- App home (Easy Access) ---

@app.get("/app", response_class=HTMLResponse)
async def app_home(request: Request, sap_session: Optional[str] = Cookie(None)):
    user = _current_user(sap_session)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    stats = {
        "materials": len(DATA.materials),
        "vendors": len(DATA.vendors),
        "customers": len(DATA.customers),
        "purchase_orders": len(DATA.purchase_orders),
        "sales_orders": len(DATA.sales_orders),
        "documents_posted": len(_documents),
    }
    return templates.TemplateResponse(request, "home.html",
                                      _ui_context(user, {"stats": stats, "active": "home",
                                                          "transaction_code": "HOME", "title": None}))


# --- Transaction screens ---

# ============================================================
# v2.11 — MD04 Stock / Requirements List — single-material drilldown.
# Matches the real MD04 layout: header band with material info, then a
# chronological "MRP elements" grid showing the stock-on-hand row pinned
# at top, followed by inbound POs and outbound customer orders sorted by
# date with a running available-qty column.
#
# Clicking a PO row routes to ME23N; clicking a customer-order row routes
# to VA03. Refresh re-queries against the live SAP data so hub-approved
# date changes show up.
#
# Defined BEFORE the generic transaction route so FastAPI matches first.
# ============================================================

@app.get("/app/transaction/MD04", response_class=HTMLResponse)
async def app_md04(request: Request,
                    sap_session: Optional[str] = Cookie(None)):
    user = _current_user(sap_session)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    material_id = request.query_params.get("material_id", "").strip()
    description = request.query_params.get("description", "").strip()
    # Backward-compat with old generic-route param names
    if not material_id:
        material_id = request.query_params.get("material_id_filter", "").strip()
    if not description:
        description = request.query_params.get("search_text", "").strip()
    hub_case_id = request.query_params.get("hub_case_id")

    # Selection screen if nothing to look up
    if not material_id and not description:
        return templates.TemplateResponse(request, "md04.html",
                                          _ui_context(user, {
                                              "transaction_code": "MD04",
                                              "title": "Stock / Requirements List",
                                              "is_selection_screen": True,
                                              "material": None,
                                              "hub_case_id": hub_case_id,
                                              "active": "MD04",
                                          }))

    # Resolve the material — check DATA.materials first, then _LEGACY_MATERIALS
    m = None
    mid_upper = material_id.upper() if material_id else ""
    if mid_upper:
        m = DATA.materials.get(mid_upper) or _LEGACY_MATERIALS.get(mid_upper)
    if not m and description:
        # Fuzzy description search across both registries
        needle = description.lower()
        for mat in list(DATA.materials.values()) + list(_LEGACY_MATERIALS.values()):
            if needle in (mat.get("description") or "").lower():
                m = mat
                break

    if not m:
        return templates.TemplateResponse(request, "md04.html",
                                          _ui_context(user, {
                                              "transaction_code": "MD04",
                                              "title": "Stock / Requirements List",
                                              "is_selection_screen": False,
                                              "material": None,
                                              "not_found_query": material_id or description,
                                              "hub_case_id": hub_case_id,
                                              "active": "MD04",
                                          }))

    mid = m["material_id"]

    # ---- Build the MRP elements timeline ----
    # Stock on hand (today, pinned at top)
    stock_rows = [s for s in DATA.stock if s.get("material_id") == mid]
    unrestricted = sum(int(s.get("unrestricted_qty", 0) or 0) for s in stock_rows)
    in_transit = sum(int(s.get("transit_transfer_qty", 0) or 0) for s in stock_rows)
    plants_str = ", ".join(sorted({s.get("plant", "?") for s in stock_rows})) or "—"

    # Inbound POs — open lines for this material from BOTH registries
    inbound: list[dict] = []
    # Generated POs (one row per line)
    for p in DATA.purchase_orders:
        if (p.get("material") == mid or p.get("material_id") == mid):
            still = int(p.get("still_to_deliver_qty", 0) or 0)
            if still <= 0:
                continue
            v = DATA.vendors.get(p.get("supplier_id")) or {}
            inbound.append({
                "element_type": "PurOrd",
                "date": p.get("delivery_date") or "",
                "doc_id": p.get("purchasing_document", ""),
                "line_no": p.get("item"),
                "party_id": p.get("supplier_id", ""),
                "party_name": v.get("name", p.get("supplier_id", "")),
                "qty": still,
                "is_receipt": True,
                "link_tcode": "ME23N",
                "link_qs": f"po_id={p.get('purchasing_document', '')}",
            })
    # Legacy POs (line items inside one PO dict)
    for po_id, legacy in _LEGACY_PURCHASE_ORDERS.items():
        for li in legacy.get("line_items", []):
            if li.get("material_id") != mid:
                continue
            if li.get("delivery_status") == "DELIVERED":
                continue
            inbound.append({
                "element_type": "PurOrd",
                "date": li.get("delivery_date") or "",
                "doc_id": po_id,
                "line_no": li.get("line_no"),
                "party_id": legacy.get("vendor_id", ""),
                "party_name": legacy.get("vendor_name", legacy.get("vendor_id", "")),
                "qty": int(li.get("quantity") or 0),
                "is_receipt": True,
                "link_tcode": "ME23N",
                "link_qs": f"po_id={po_id}",
            })

    # v2.20+ — newly-created POs (hub writes), same nested shape as legacy
    for po_id, new_po in _NEW_POS.items():
        for li in new_po.get("line_items", []):
            if li.get("material_id") != mid:
                continue
            inbound.append({
                "element_type": "PurOrd",
                "date": li.get("delivery_date") or "",
                "doc_id": po_id,
                "line_no": li.get("line_no"),
                "party_id": new_po.get("vendor_id", ""),
                "party_name": new_po.get("vendor_name", new_po.get("vendor_id", "")),
                "qty": int(li.get("quantity") or 0),
                "is_receipt": True,
                "link_tcode": "ME23N",
                "link_qs": f"po_id={po_id}",
            })

    # Outbound customer orders — open SO lines for this material
    outbound: list[dict] = []
    for s in DATA.sales_orders:
        if s.get("material") != mid and s.get("material_id") != mid:
            continue
        # Open status only — sold-but-not-delivered
        if s.get("delivery_status") in ("FULLY_DELIVERED", "DELIVERED", "CLOSED"):
            continue
        cust_id = s.get("customer_id", "")
        cust = DATA.customers.get(cust_id) or {}
        qty = int(s.get("order_quantity_item", s.get("order_qty", 0)) or 0)
        if qty <= 0:
            continue
        outbound.append({
            "element_type": "CustOrd",
            "date": s.get("requested_delivery_date") or s.get("document_date", ""),
            "doc_id": s.get("sales_document", ""),
            "line_no": s.get("item"),
            "party_id": cust_id,
            "party_name": cust.get("name", cust_id),
            "qty": qty,
            "is_receipt": False,
            "link_tcode": "VA03",
            "link_qs": f"so_id={s.get('sales_document', '')}",
        })

    # Combine + sort chronologically
    timeline = inbound + outbound
    timeline.sort(key=lambda r: r["date"] or "9999-12-31")

    # Compute running available quantity
    running = unrestricted
    for row in timeline:
        if row["is_receipt"]:
            running += row["qty"]
        else:
            running -= row["qty"]
        row["available_qty"] = running

    # Resolve preferred vendor name for header band
    pref_v = DATA.vendors.get(m.get("preferred_vendor_id")) or {}
    pref_v_name = pref_v.get("name") or m.get("preferred_vendor_id") or "—"

    material_context = {
        "material_id": mid,
        "description": m.get("description", "?"),
        "material_type": m.get("material_type", "?"),
        "material_group": m.get("material_group", "?"),
        "base_unit": m.get("base_unit", "EA"),
        "std_cost": str(m.get("standard_cost", "—")),
        "list_price": str(m.get("list_price") or "—"),
        "currency": m.get("currency", "AUD"),
        "preferred_vendor": pref_v_name,
        "plants": plants_str,
        "salable": m.get("salable", False),
    }

    stock_summary = {
        "unrestricted": unrestricted,
        "in_transit": in_transit,
        "stock_rows": len(stock_rows),
        "inbound_count": len(inbound),
        "inbound_qty": sum(r["qty"] for r in inbound),
        "outbound_count": len(outbound),
        "outbound_qty": sum(r["qty"] for r in outbound),
    }

    return templates.TemplateResponse(request, "md04.html",
                                      _ui_context(user, {
                                          "transaction_code": "MD04",
                                          "title": "Stock / Requirements List",
                                          "is_selection_screen": False,
                                          "material": material_context,
                                          "stock_summary": stock_summary,
                                          "timeline": timeline,
                                          "hub_case_id": hub_case_id,
                                          "active": "MD04",
                                      }))


# ============================================================
# v2.15 — VA03 Display Sales Order — dedicated route mirroring ME23N for SO.
# Lands here from hub deep-link after Approve & Create Sales Order.
# ============================================================

@app.get("/app/transaction/VA03", response_class=HTMLResponse)
async def app_va03(request: Request, sap_session: Optional[str] = Cookie(None)):
    user = _current_user(sap_session)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    so_id = request.query_params.get("so_id", "").strip()
    hub_case_id = request.query_params.get("hub_case_id")

    if not so_id:
        # Selection screen
        return templates.TemplateResponse(request, "va03.html", _ui_context(user, {
            "transaction_code": "VA03",
            "title": "Display Sales Order",
            "is_selection_screen": True,
            "so": None,
            "hub_case_id": hub_case_id,
            "active": "VA03",
            "recent_sos": list(_LEGACY_SALES_ORDERS.values())[:20],
        }))

    so = _LEGACY_SALES_ORDERS.get(so_id.upper())
    if not so:
        return templates.TemplateResponse(request, "va03.html", _ui_context(user, {
            "transaction_code": "VA03",
            "title": "Display Sales Order",
            "is_selection_screen": True,
            "so": None,
            "not_found": so_id,
            "hub_case_id": hub_case_id,
            "active": "VA03",
            "recent_sos": list(_LEGACY_SALES_ORDERS.values())[:20],
        }))

    # Resolve customer info
    cust = DATA.customers.get(so.get("customer_id", "").upper()) or {}
    return templates.TemplateResponse(request, "va03.html", _ui_context(user, {
        "transaction_code": "VA03",
        "title": "Display Sales Order",
        "is_selection_screen": False,
        "so": so,
        "customer": cust,
        "hub_case_id": hub_case_id,
        "active": "VA03",
    }))


# ============================================================
# layout matching the real ME22N/ME23N screenshot. Click-through target
# from MD04 outstanding-PO rows and from the hub Recommended Action.
# MUST be defined BEFORE the generic `/app/transaction/{transaction_code}`
# route below so FastAPI matches the literal "ME23"/"ME23N" path first.
# ============================================================

@app.get("/app/transaction/ME23", response_class=HTMLResponse)
@app.get("/app/transaction/ME23N", response_class=HTMLResponse)
async def app_me23(request: Request,
                    sap_session: Optional[str] = Cookie(None)):
    user = _current_user(sap_session)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    po_id = request.query_params.get("po_id", "").strip()
    hub_case_id = request.query_params.get("hub_case_id")

    if not po_id:
        return templates.TemplateResponse(request, "me23.html",
                                          _ui_context(user, {
                                              "transaction_code": "ME23N",
                                              "title": "Display Purchase Order",
                                              "is_selection_screen": True,
                                              "po": None,
                                              "hub_case_id": hub_case_id,
                                              "active": "ME23N",
                                          }))

    # Resolve PO — newly-created (hub writes) first, then legacy, then generated
    po_detail: dict | None = None
    po_id_upper = po_id.upper()
    if po_id_upper in _NEW_POS:
        new_po = _NEW_POS[po_id_upper]
        po_detail = {
            "po_id": new_po["po_id"],
            "vendor_id": new_po.get("vendor_id"),
            "vendor_name": new_po.get("vendor_name", new_po.get("vendor_id", "?")),
            "status": new_po.get("status", "RELEASED"),
            "doc_type": new_po.get("doc_type", "NB Standard PO"),
            "doc_date": new_po.get("doc_date", ""),
            "currency": new_po.get("currency", "AUD"),
            "total_value": new_po.get("total_value", "?"),
            "line_items": [
                {
                    "line_no": li.get("line_no"),
                    "status": "",  # newly issued — nothing delivered yet
                    "material_id": li.get("material_id", ""),
                    "short_text": li.get("description", ""),
                    "quantity": li.get("quantity"),
                    "unit": li.get("unit", "EA"),
                    "delivery_date": li.get("delivery_date"),
                    "net_price": li.get("unit_price"),
                    "currency": new_po.get("currency", "AUD"),
                    "per": 1,
                }
                for li in new_po.get("line_items", [])
            ],
        }
    elif po_id_upper in _LEGACY_PURCHASE_ORDERS:
        legacy = _LEGACY_PURCHASE_ORDERS[po_id_upper]
        po_detail = {
            "po_id": legacy["po_id"],
            "vendor_id": legacy.get("vendor_id"),
            "vendor_name": legacy.get("vendor_name", legacy.get("vendor_id", "?")),
            "status": legacy.get("status", "RELEASED"),
            "doc_type": "NB Standard PO",
            "doc_date": "2026-02-15",
            "currency": legacy.get("currency", "AUD"),
            "total_value": legacy.get("total_value", "?"),
            "line_items": [
                {
                    "line_no": li.get("line_no"),
                    "status": "✓" if li.get("delivery_status") == "DELIVERED" else "",
                    "material_id": li.get("material_id", ""),
                    "short_text": li.get("description", li.get("short_text", "")),
                    "quantity": li.get("quantity"),
                    "unit": "EA",
                    "delivery_date": li.get("delivery_date"),
                    "net_price": li.get("unit_price"),
                    "currency": legacy.get("currency", "AUD"),
                    "per": 1,
                }
                for li in legacy.get("line_items", [])
            ],
        }
    else:
        lines = [p for p in DATA.purchase_orders
                 if p.get("purchasing_document") == po_id_upper]
        if lines:
            first = lines[0]
            total = sum(float(l.get("net_price", 0)) * int(l.get("order_quantity", 0))
                        for l in lines)
            v = DATA.vendors.get(first.get("supplier_id")) or {}
            po_detail = {
                "po_id": po_id_upper,
                "vendor_id": first.get("supplier_id"),
                "vendor_name": v.get("name", first.get("supplier_id", "?")),
                "status": "RELEASED",
                "doc_type": "NB Standard PO",
                "doc_date": str(first.get("document_date", "")),
                "currency": first.get("currency", "AUD"),
                "total_value": f"{total:.2f}",
                "line_items": [
                    {
                        "line_no": int(l.get("item", 10)),
                        "status": "✓" if not int(l.get("still_to_deliver_qty", 0) or 0) else "",
                        "material_id": l.get("material") or l.get("material_id", ""),
                        "short_text": l.get("short_text") or l.get("description", ""),
                        "quantity": l.get("order_quantity"),
                        "unit": "EA",
                        "delivery_date": l.get("delivery_date"),
                        "net_price": l.get("net_price"),
                        "currency": l.get("currency", "AUD"),
                        "per": 1,
                    }
                    for l in sorted(lines, key=lambda x: int(x.get("item", 0)))
                ],
            }

    return templates.TemplateResponse(request, "me23.html",
                                      _ui_context(user, {
                                          "transaction_code": "ME23N",
                                          "title": "Display Purchase Order",
                                          "is_selection_screen": False,
                                          "po": po_detail,
                                          "po_id_input": po_id,
                                          "hub_case_id": hub_case_id,
                                          "active": "ME23N",
                                      }))


@app.get("/app/transaction/{transaction_code}", response_class=HTMLResponse)
async def app_transaction(transaction_code: str, request: Request,
                           sap_session: Optional[str] = Cookie(None)):
    user = _current_user(sap_session)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    code = transaction_code.upper()
    runner = _REPORT_RUNNERS.get(code)
    if not runner:
        raise HTTPException(404, f"Unknown transaction code: {transaction_code}")

    # Build filters from query params, excluding internal _show_selection
    # and the hub_case_id back-link (which is metadata, not a filter)
    filters = {}
    show_selection = False
    hub_case_id = None
    for k, v in request.query_params.items():
        if k == "_show_selection":
            show_selection = True
            continue
        if k == "hub_case_id":
            hub_case_id = v
            continue
        if v:
            filters[k] = v

    # Selection screen vs. result screen
    is_selection_screen = show_selection or not filters

    title = {
        "MD04": "Stock / Requirements List",
        "VL06G": "Outbound Deliveries — In Transit",
        "VA03": "List of Sales Orders",
        "ME2N60": "Purchase Order History",
        "MB420": "Stock on Hand",
        "ME23": "Display Purchase Order",
        "ME23N": "Display Purchase Order",
    }.get(code, code)

    result = None
    if not is_selection_screen:
        result = runner(**filters)
        # Convert Decimals for template rendering
        result = _to_jsonable(result)

    # Build a query-string for the Export CSV link so filters carry through
    from urllib.parse import urlencode
    filter_query_string = urlencode(filters)

    return templates.TemplateResponse(request, "transaction.html",
                                      _ui_context(user, {
                                          "transaction_code": code,
                                          "title": title,
                                          "is_selection_screen": is_selection_screen,
                                          "filters": filters,
                                          "filter_query_string": filter_query_string,
                                          "hub_case_id": hub_case_id,
                                          "result": result,
                                          "active": code,
                                      }))


@app.get("/app/transaction/{transaction_code}/export")
async def app_transaction_export(transaction_code: str, request: Request,
                                  sap_session: Optional[str] = Cookie(None)):
    """Export a transaction's report data as CSV. Same filters as the HTML view."""
    from fastapi.responses import Response
    import csv
    import io
    from datetime import datetime as _dt

    user = _current_user(sap_session)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    code = transaction_code.upper()
    runner = _REPORT_RUNNERS.get(code)
    if not runner:
        raise HTTPException(404, f"Unknown transaction code: {transaction_code}")

    filters = {k: v for k, v in request.query_params.items() if v and k != "_show_selection"}
    result = _to_jsonable(runner(**filters))

    # Build CSV in memory
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([label for _, label in result["columns"]])
    for row in result["rows"]:
        writer.writerow([
            "" if (v := row.get(key)) is None or v == "" else str(v)
            for key, _ in result["columns"]
        ])

    timestamp = _dt.utcnow().strftime("%Y%m%d_%H%M%S")
    filename = f"{code}_{timestamp}.csv"
    csv_bytes = buf.getvalue().encode("utf-8-sig")  # BOM so Excel reads UTF-8 correctly
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Content-Type": "text/csv; charset=utf-8",
    }
    return Response(content=csv_bytes, headers=headers, media_type="text/csv")


# ============================================================
# Internal: report runners (pulled from old mock_sap.py)
# ============================================================

def _run_md04(material_id_filter=None, material_group_filter=None,
              material_type_filter=None, search_text=None, plant_filter=None):
    rows = []
    materials = DATA.materials
    for mat_id, m in materials.items():
        if material_id_filter and material_id_filter.upper() not in mat_id.upper():
            continue
        if material_group_filter and m["material_group"] != material_group_filter:
            continue
        if material_type_filter and m["material_type"] != material_type_filter:
            continue
        if search_text:
            sl = search_text.lower()
            if sl not in mat_id.lower() and sl not in m["description"].lower():
                continue
        stock_for_mat = [s for s in DATA.stock if s["material_id"] == mat_id]
        if plant_filter:
            stock_for_mat = [s for s in stock_for_mat if s["plant"] == plant_filter]
        unrestricted = sum(s["unrestricted_qty"] for s in stock_for_mat)
        in_transit = sum(s["transit_transfer_qty"] for s in stock_for_mat)
        rows.append({
            "material": mat_id, "description": m["description"],
            "material_type": m["material_type"], "material_group": m["material_group"],
            "material_group_desc": MATERIAL_GROUPS.get(m["material_group"], ""),
            "base_unit": m["base_unit"],
            "standard_cost": str(m["standard_cost"]),
            "list_price": str(m["list_price"]) if m["list_price"] else "",
            "currency": m["currency"],
            "preferred_vendor": m.get("preferred_vendor_id") or "",
            "stock_unrestricted": unrestricted,
            "stock_in_transit": in_transit,
            "salable": "Yes" if m["salable"] else "No",
            "is_subcomponent": "Yes" if m["is_subcomponent"] else "No",
        })
    columns = [
        ("material", "Material"), ("description", "Description"),
        ("material_type", "Type"), ("material_group_desc", "Group"),
        ("base_unit", "BUn"), ("standard_cost", "Std Cost"),
        ("list_price", "List"), ("currency", "Curr"),
        ("preferred_vendor", "Pref. Vendor"), ("stock_unrestricted", "Stock"),
        ("stock_in_transit", "In Transit"), ("salable", "Sold"),
        ("is_subcomponent", "Sub"),
    ]
    return {"transaction": "MD04", "title": "Stock / Requirements List",
            "columns": columns, "rows": rows, "row_count": len(rows)}


def _run_vl06g(material_filter=None, ship_to_filter=None, plant_filter=None,
               date_from=None, date_to=None):
    rows = []
    for d in DATA.deliveries:
        if d["goods_movement_status"] == "C":
            continue
        if material_filter and material_filter.upper() not in d["material"].upper():
            continue
        if ship_to_filter and ship_to_filter not in d["ship_to_party"]:
            continue
        if plant_filter and d["plant"] != plant_filter:
            continue
        if date_from and d["delivery_date_from"] < date_from:
            continue
        if date_to and d["delivery_date_to"] > date_to:
            continue
        rows.append(d)
    columns = [
        ("delivery", "Delivery"), ("ship_to_party_name", "Ship-to"),
        ("purchasing_document", "Purchasing Doc"), ("item", "Item"),
        ("material", "Material"), ("item_description", "Item Description"),
        ("delivery_quantity", "Del. Qty"), ("picking_quantity", "Picking Qty"),
        ("actual_delivery_qty", "Actual Del."), ("created_by", "Created By"),
        ("storage_location", "Sloc"), ("material_avail_date", "Mat. Avail."),
        ("delivery_date_from", "Deliv. From"), ("delivery_date_to", "Deliv. To"),
        ("actual_gds_mvmnt_date", "Act. GM Date"), ("billing_block", "Bill. Blk"),
        ("sold_to_party", "Sold-to"), ("ship_to_party", "Ship-to"),
        ("goods_movement_status_desc", "GM Status"),
        ("picking_status_desc", "Picking"), ("processing_status_desc", "Processing"),
    ]
    return {"transaction": "VL06G", "title": "List of Outbound Deliveries — In Transit",
            "columns": columns, "rows": rows, "row_count": len(rows)}


def _run_va03(material_filter=None, customer_filter=None, status_filter=None,
              date_from=None, date_to=None):
    rows = []
    for s in DATA.sales_orders:
        if material_filter and material_filter.upper() not in s["material"].upper():
            continue
        if customer_filter and customer_filter not in s["sold_to_party"]:
            continue
        if status_filter and s["overall_delivery_status"] != status_filter:
            continue
        if date_from and s["document_date"] < date_from:
            continue
        if date_to and s["document_date"] > date_to:
            continue
        rows.append(s)
    columns = [
        ("overall_delivery_status_desc", "Delivery Status"),
        ("sales_document", "Sales Doc"), ("sales_document_item", "Item"),
        ("sales_document_type_desc", "Type"), ("customer_reference", "Customer Ref"),
        ("sold_to_party", "Sold-to"), ("sold_to_party_name", "Sold-to Name"),
        ("material", "Material"), ("material_description", "Material Description"),
        ("material_avail_date", "Mat. Avail. Date"), ("delivery_date", "Delivery Date"),
        ("order_quantity_schedule", "Sched. Qty"),
        ("confirmed_quantity_schedule", "Confirmed Qty"),
        ("storage_location", "Sloc"), ("created_by", "Created By"),
        ("created_on", "Created On"), ("plant", "Plant"),
        ("document_date", "Doc Date"), ("reason_for_rejection", "Reason"),
        ("sales_document_type", "Doc Type"), ("order_quantity_item", "Item Qty"),
        ("sales_unit", "Unit"), ("net_value_item", "Net Value"),
        ("document_currency", "Curr"), ("division_name", "Division"),
        ("net_price", "Net Price"), ("exchange_rate", "Ex. Rate"),
        ("billing_block_desc", "Billing Block"),
        ("delivery_block_desc", "Delivery Block"),
        ("pricing_unit", "Per"), ("schedule_line_number", "Schedule"),
        ("goods_issue_date", "GI Date"),
    ]
    return {"transaction": "VA03", "title": "List of Sales Orders",
            "columns": columns, "rows": rows, "row_count": len(rows)}


def _run_me2n60(material_filter=None, vendor_filter=None, status_filter=None,
                date_from=None, date_to=None):
    rows = []
    for p in DATA.purchase_orders:
        if material_filter and material_filter.upper() not in p["material"].upper():
            continue
        if vendor_filter and vendor_filter not in p["supplier_id"]:
            continue
        if status_filter:
            if status_filter == "open" and p["still_to_deliver_qty"] == 0:
                continue
            if status_filter == "complete" and p["still_to_deliver_qty"] != 0:
                continue
        if date_from and p["document_date"] < date_from:
            continue
        if date_to and p["document_date"] > date_to:
            continue
        rows.append(p)
    columns = [
        ("purchasing_document", "PO"), ("item", "Item"),
        ("purchasing_doc_type", "Type"), ("purchasing_group", "Pur. Group"),
        ("document_date", "Doc Date"), ("supplier_name", "Supplier"),
        ("material", "Material"), ("short_text", "Short Text"),
        ("order_quantity", "Order Qty"), ("order_unit", "Unit"),
        ("currency", "Curr"), ("net_price", "Net Price"),
        ("net_order_value", "Net Value"), ("still_to_deliver_qty", "Open Qty"),
        ("still_to_deliver_value", "Open Value"), ("delivery_date", "Delivery"),
        ("qty_delivered", "Delivered"), ("outline_agreement", "Agreement"),
        ("material_group", "Mat. Group"), ("purchase_requisition", "PR"),
        ("stat_rel_del_date", "Stat. Del."), ("storage_location", "Sloc"),
        ("still_to_invoice_qty", "Open Inv."), ("acct_assignment_cat", "Acct"),
        ("deletion_indicator", "Del."),
    ]
    return {"transaction": "ME2N60", "title": "Purchase Order History",
            "columns": columns, "rows": rows, "row_count": len(rows)}


def _run_mb420(material_filter=None, plant_filter=None,
               storage_loc_filter=None, material_type_filter=None):
    rows = []
    for s in DATA.stock:
        if material_filter and material_filter.upper() not in s["material_id"].upper():
            continue
        if plant_filter and s["plant"] != plant_filter:
            continue
        if storage_loc_filter and s["storage_location"] != storage_loc_filter:
            continue
        if material_type_filter and s["material_type"] != material_type_filter:
            continue
        rows.append(s)
    columns = [
        ("material_id", "Material"), ("material_description", "Material Description"),
        ("plant", "Plant"), ("storage_location", "Sloc"),
        ("base_unit", "BUn"), ("storage_loc_description", "Sloc Description"),
        ("unrestricted_qty", "Unrestricted"), ("currency", "Curr"),
        ("value_unrestricted", "Value Unrestr."), ("transit_transfer_qty", "In Transit"),
        ("restricted_qty", "Restricted"), ("value_restricted", "Value Restr."),
        ("blocked_qty", "Blocked"), ("value_blocked", "Value Blkd"),
        ("material_type", "Type"), ("material_group", "Group"),
    ]
    return {"transaction": "MB420", "title": "Stock on Hand by Plant / Storage Location",
            "columns": columns, "rows": rows, "row_count": len(rows)}


_REPORT_RUNNERS = {
    "MD04": _run_md04,
    "VL06G": _run_vl06g,
    "VA03": _run_va03,
    "ME2N60": _run_me2n60,
    "MB420": _run_mb420,
}


# ============================================================
# Legacy seed materials for demo scenarios — fan-business themed.
# Drives the "motor price drift" demo and the "PO delay" demo.
# ============================================================

_LEGACY_MATERIALS = {
    "30000901": {
        "material_id": "30000901",
        "description": "AC Motor Unit 3000W — industrial fan grade",
        "material_type": "HAWA", "material_group": "PRT-MOT",
        "preferred_vendor_id": "V00101",  # Brisbane Electric Motors
        "standard_cost": Decimal("680"), "list_price": Decimal("799"),
        "currency": "AUD", "salable": True, "is_subcomponent": False,
        "base_unit": "EA",
        "pricing": {
            "2025": {"price": Decimal("898"), "currency": "AUD",
                     "valid_from": "2025-01-01", "valid_to": "2025-12-31"},
            "2026": {"price": Decimal("799"), "currency": "AUD",
                     "valid_from": "2026-01-01", "valid_to": "2026-12-31"},
        },
    },
    "30000902": {
        "material_id": "30000902",
        "description": "Aluminium fan blade 1200mm, balanced",
        "material_type": "HAWA", "material_group": "PRT-BLD",
        "preferred_vendor_id": "V00105",  # Apex Aluminium Blades
        "standard_cost": Decimal("142"), "list_price": Decimal("169"),
        "currency": "AUD", "salable": True, "is_subcomponent": False,
        "base_unit": "EA",
        "pricing": {
            "2025": {"price": Decimal("175"), "currency": "AUD",
                     "valid_from": "2025-01-01", "valid_to": "2025-12-31"},
            "2026": {"price": Decimal("169"), "currency": "AUD",
                     "valid_from": "2026-01-01", "valid_to": "2026-12-31"},
        },
    },
    "30000903": {
        "material_id": "30000903",
        "description": "DC Motor Unit 1500W — industrial fan grade",
        "material_type": "HAWA", "material_group": "PRT-MOT",
        "preferred_vendor_id": "V00309",  # Premium Motor Co.
        "standard_cost": Decimal("460"), "list_price": Decimal("542"),
        "currency": "AUD", "salable": True, "is_subcomponent": False,
        "base_unit": "EA",
        "pricing": {
            "2026": {"price": Decimal("542"), "currency": "AUD",
                     "valid_from": "2026-01-01", "valid_to": "2026-12-31"},
        },
    },
    "30000904": {
        "material_id": "30000904",
        "description": "EC Motor Drive Controller",
        "material_type": "HAWA", "material_group": "PRT-CTL",
        "preferred_vendor_id": "V00107",  # Stellar Electronics
        "standard_cost": Decimal("275"), "list_price": Decimal("325"),
        "currency": "AUD", "salable": True, "is_subcomponent": False,
        "base_unit": "EA",
        "pricing": {
            "2026": {"price": Decimal("325"), "currency": "AUD",
                     "valid_from": "2026-01-01", "valid_to": "2026-12-31"},
        },
    },
    "30000905": {
        "material_id": "30000905",
        "description": "Motor Mounting Bracket Heavy Duty",
        "material_type": "HAWA", "material_group": "PRT-MNT",
        "preferred_vendor_id": "V00308",  # Continental Steel & Frame
        "standard_cost": Decimal("44"), "list_price": Decimal("52"),
        "currency": "AUD", "salable": True, "is_subcomponent": False,
        "base_unit": "EA",
        "pricing": {
            "2026": {"price": Decimal("52"), "currency": "AUD",
                     "valid_from": "2026-01-01", "valid_to": "2026-12-31"},
        },
    },
}

_LEGACY_PURCHASE_ORDERS = {
    "PO00007821": {
        "po_id": "PO00007821", "vendor_id": "V00309",
        "vendor_name": "Premium Motor Co.", "status": "RELEASED",
        "currency": "AUD",
        "line_items": [
            {"line_no": 10, "material_id": "30000901",
             "description": "AC Motor Unit 3000W", "quantity": 4,
             "unit_price": "799", "line_total": "3196",
             "delivery_date": "2026-04-15", "delivery_status": "PENDING"},
            {"line_no": 20, "material_id": "30000903",
             "description": "DC Motor Unit 1500W", "quantity": 4,
             "unit_price": "542", "line_total": "2168",
             "delivery_date": "2026-04-15", "delivery_status": "PENDING"},
            {"line_no": 30, "material_id": "30000904",
             "description": "EC Motor Drive Controller", "quantity": 4,
             "unit_price": "325", "line_total": "1300",
             "delivery_date": "2026-04-15", "delivery_status": "PENDING"},
            {"line_no": 40, "material_id": "30000905",
             "description": "Motor Mounting Bracket Heavy", "quantity": 4,
             "unit_price": "52", "line_total": "208",
             "delivery_date": "2026-04-15", "delivery_status": "PENDING"},
        ],
        "total_value": "6872",
    },
}
