"""
Mock SAP — HTTP client to the standalone SAP service on port 8001.

This module preserves the SAME function signatures the agents and orchestrator
were using before, so nothing else in the codebase had to change. The
internals route every call through HTTP to the SAP service.

Failure modes:
  - SAP unreachable → returns None (treated as "not found" — hub routes to
    human review, which is the architectural property the build relies on)
  - SAP returns 404 → returns None
  - SAP returns 401 → logs and returns None
  - SAP returns 5xx → logs and returns None for reads, success=False for writes

Configuration:
  SAP_SERVICE_URL — default http://127.0.0.1:8001
  SAP_HUB_TOKEN   — default 'demo-shared-secret-change-me'
"""
from __future__ import annotations

import logging
import os
from typing import Any, Optional

import httpx

# Reference data the hub knows locally
from .sap_data import MATERIAL_GROUPS, PLANTS, STORAGE_LOCATIONS, PRICING_TIERS

log = logging.getLogger("hub.mock_sap_client")

SAP_SERVICE_URL = os.environ.get("SAP_SERVICE_URL", "http://127.0.0.1:8001").rstrip("/")
HUB_TOKEN = os.environ.get("SAP_HUB_TOKEN", "demo-shared-secret-change-me")
TIMEOUT = float(os.environ.get("SAP_SERVICE_TIMEOUT", "5.0"))


def _headers() -> dict:
    return {"X-Hub-Token": HUB_TOKEN, "Content-Type": "application/json"}


_client: Optional[httpx.Client] = None


def _get_client() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(timeout=TIMEOUT, headers=_headers())
    return _client


def _safe_get(path: str, params: dict | None = None) -> Optional[dict]:
    url = f"{SAP_SERVICE_URL}{path}"
    try:
        r = _get_client().get(url, params=params)
    except (httpx.ConnectError, httpx.ReadTimeout, httpx.WriteTimeout, httpx.NetworkError) as e:
        log.warning("SAP unreachable (%s): GET %s", e.__class__.__name__, path)
        return None
    if r.status_code == 404:
        return None
    if r.status_code == 401:
        log.error("SAP unauthorized (check SAP_HUB_TOKEN): GET %s", path)
        return None
    if r.status_code >= 500:
        log.error("SAP server error %s: GET %s — %s", r.status_code, path, r.text[:200])
        return None
    if r.status_code != 200:
        log.warning("SAP unexpected %s: GET %s", r.status_code, path)
        return None
    try:
        return r.json()
    except Exception:
        return None


def _safe_post(path: str, body: dict) -> Optional[dict]:
    url = f"{SAP_SERVICE_URL}{path}"
    try:
        r = _get_client().post(url, json=body)
    except (httpx.ConnectError, httpx.ReadTimeout, httpx.WriteTimeout, httpx.NetworkError) as e:
        log.warning("SAP unreachable (%s): POST %s", e.__class__.__name__, path)
        return None
    if r.status_code == 200:
        try:
            return r.json()
        except Exception:
            return None
    detail = None
    try:
        detail = r.json().get("detail")
    except Exception:
        detail = r.text[:200]
    log.error("SAP non-200 %s: POST %s — %s", r.status_code, path, detail)
    return None


# ============================================================
# Health (used by the hub UI to surface SAP status)
# ============================================================

def health() -> Optional[dict]:
    url = f"{SAP_SERVICE_URL}/health"
    try:
        r = httpx.get(url, timeout=2.0)
    except Exception:
        return None
    if r.status_code != 200:
        return None
    try:
        return r.json()
    except Exception:
        return None


# ============================================================
# Read functions — same signatures as v2.3
# ============================================================

def lookup_vendor(vendor_name_or_id: Optional[str]) -> Optional[dict]:
    if not vendor_name_or_id:
        return None
    key = vendor_name_or_id.strip()
    if key.upper().startswith("V") and len(key) >= 4 and key.upper()[1:].isdigit():
        result = _safe_get(f"/api/vendor/{key.upper()}")
        if result:
            return result
    return _safe_get("/api/vendor/by-name", params={"name": key})


def lookup_material_by_description(description: str) -> Optional[dict]:
    if not description:
        return None
    return _safe_get("/api/material/by-description", params={"description": description})


def lookup_material_by_id(material_id: str) -> Optional[dict]:
    if not material_id:
        return None
    return _safe_get(f"/api/material/{material_id}")


def lookup_pricing(material_id: str, year: str | int) -> Optional[dict]:
    if not material_id:
        return None
    return _safe_get(f"/api/material/{material_id}/pricing/{year}")


def lookup_purchase_order(po_id: str) -> Optional[dict]:
    if not po_id:
        return None
    return _safe_get(f"/api/purchase-order/{po_id.upper()}")


def lookup_sales_order(so_id: str) -> Optional[dict]:
    """v2.16 — fetch a hub-created sales order back from SAP for use in
    email drafts (so the draft uses authoritative SAP-assigned data)."""
    if not so_id:
        return None
    return _safe_get(f"/api/sales-order/{so_id.upper()}")


def lookup_customer(customer_id_or_name: Optional[str]) -> Optional[dict]:
    if not customer_id_or_name:
        return None
    key = customer_id_or_name.strip()
    if key.upper().startswith("C") and len(key) >= 4:
        return _safe_get(f"/api/customer/{key.upper()}")
    return None


def lookup_bom(material_id: str) -> Optional[list[dict]]:
    """Not yet exposed by SAP service. Returns None."""
    return None


# Cost center is internal to the hub
COST_CENTER_BUDGETS: dict[str, dict] = {
    "CC-1001": {"name": "Engineering", "budget_usd": 250_000, "spent_usd": 187_400},
    "CC-1002": {"name": "Design", "budget_usd": 80_000, "spent_usd": 41_200},
    "CC-2001": {"name": "Sales", "budget_usd": 150_000, "spent_usd": 92_100},
    "CC-3001": {"name": "Operations", "budget_usd": 120_000, "spent_usd": 68_900},
}


def lookup_cost_center(cost_center_id: Optional[str]) -> Optional[dict]:
    if not cost_center_id:
        return None
    return COST_CENTER_BUDGETS.get(cost_center_id.upper())


# ============================================================
# Reports
# ============================================================

REPORT_CATALOGUE = {
    "MD04":   {"name": "Material Search",        "description": "Browse materials with stock summary"},
    "VL06G":  {"name": "Outbound Deliveries",    "description": "In-transit deliveries monitor"},
    "VA03":   {"name": "Sales Order List",       "description": "Sales orders with delivery status"},
    "ME2N60": {"name": "Purchase Order History", "description": "POs with open/delivered/invoiced status"},
    "MB420":  {"name": "Stock on Hand",          "description": "Material stock by plant + storage location"},
}


def run_report(transaction_code: str, filters: dict | None = None) -> dict:
    """Run a transaction report via the SAP service. Graceful degradation
    on unavailability — returns row_count=0 plus sap_unavailable flag."""
    code = transaction_code.upper()
    if code not in REPORT_CATALOGUE:
        raise ValueError(f"Unknown transaction code: {transaction_code}")
    body = {"filters": filters or {}}
    result = _safe_post(f"/api/report/{code}", body)
    if result is None:
        return {
            "transaction": code,
            "title": REPORT_CATALOGUE[code]["name"],
            "columns": [],
            "rows": [],
            "row_count": 0,
            "sap_unavailable": True,
        }
    return result


# ============================================================
# Bulk-fetch helpers — used by the hub's analytical report engine.
# Same architectural property as everything else: the agent fetches raw data;
# the report engine (pure Python) joins/computes deterministically.
# ============================================================

def bulk_fetch_vendors_and_pos() -> dict:
    """Vendor master + POs (all). For vendor scorecard report."""
    data = _safe_get("/api/bulk/vendors-and-pos")
    if data is None:
        return {"vendors": [], "purchase_orders": [], "sap_unavailable": True}
    return data


def bulk_fetch_stock_and_sales(days_back: int = 90) -> dict:
    """Materials + stock + recent SOs. For slow-moving stock report."""
    data = _safe_get("/api/bulk/stock-and-sales", params={"days_back": days_back})
    if data is None:
        return {"materials": [], "stock": [], "recent_sales_orders": [], "sap_unavailable": True}
    return data


def bulk_fetch_open_pos() -> dict:
    """All open POs + vendor master. For open commitment summary."""
    data = _safe_get("/api/bulk/open-pos")
    if data is None:
        return {"purchase_orders": [], "vendors": [], "sap_unavailable": True}
    return data


def bulk_fetch_customers() -> dict:
    """All customers. For KYC compliance checks (v2.8)."""
    data = _safe_get("/api/bulk/customers")
    if data is None:
        return {"customers": [], "sap_unavailable": True}
    return data


# ============================================================
# Writes
# ============================================================

def create_purchase_requisition(payload: dict, correlation_id: str) -> dict:
    body = {"correlation_id": correlation_id, "payload": payload}
    result = _safe_post("/api/write/purchase-requisition", body)
    if result is None:
        return {"success": False, "message": "SAP service unavailable; PR not created."}
    _record_local_doc(result, doc_type="PURCHASE_REQUISITION", correlation_id=correlation_id, payload=payload)
    return result


def update_po_delivery_date(po_id: str, new_date: str,
                             reason: str, correlation_id: str,
                             line_no: int | None = None,
                             line_nos: list[int] | None = None) -> dict:
    """Update delivery date on one or more lines of a PO.

    Pass either line_no (legacy single-line) or line_nos (multi-line).
    """
    body: dict = {"correlation_id": correlation_id, "po_id": po_id,
                  "new_date": new_date, "reason": reason}
    if line_nos:
        body["line_nos"] = line_nos
    elif line_no is not None:
        body["line_no"] = line_no
    result = _safe_post("/api/write/po-date-update", body)
    if result is None:
        return {"success": False, "message": f"SAP service unavailable; PO {po_id} not updated."}
    _record_local_doc(result, doc_type="PO_DATE_UPDATE", correlation_id=correlation_id,
                      payload={"po_id": po_id,
                                "line_no": line_no, "line_nos": line_nos,
                                "new_date": new_date, "reason": reason})
    return result


def update_material_price(material_id: str, new_price: str, currency: str,
                           valid_from: str, reason: str, correlation_id: str) -> dict:
    body = {"correlation_id": correlation_id, "material_id": material_id,
            "new_price": new_price, "currency": currency,
            "valid_from": valid_from, "reason": reason}
    result = _safe_post("/api/write/material-price", body)
    if result is None:
        return {"success": False, "message": f"SAP service unavailable; price for {material_id} not updated."}
    _record_local_doc(result, doc_type="PRICE_UPDATE", correlation_id=correlation_id,
                      payload={"material_id": material_id, "new_price": new_price,
                               "currency": currency, "valid_from": valid_from, "reason": reason})
    return result


def update_material_lead_time(material_id: str, new_lead_time_days: int,
                               reason: str, correlation_id: str) -> dict:
    """v2.15 — update lead time on a material."""
    body = {"correlation_id": correlation_id, "material_id": material_id,
            "new_lead_time_days": int(new_lead_time_days), "reason": reason}
    result = _safe_post("/api/write/material-lead-time", body)
    if result is None:
        return {"success": False, "message": f"SAP service unavailable; lead time on {material_id} not updated."}
    _record_local_doc(result, doc_type="LEAD_TIME_UPDATE", correlation_id=correlation_id,
                      payload={"material_id": material_id,
                               "new_lead_time_days": new_lead_time_days, "reason": reason})
    return result


def create_sales_order(customer_id: str, customer_name: str, items: list[dict],
                        correlation_id: str,
                        requested_delivery_date: str = "",
                        promised_dispatch_date: str = "",
                        customer_po_reference: str = "",
                        notes: str = "") -> dict:
    """v2.15 — create a sales order. Returns dict with success/document_id/etc."""
    body = {"correlation_id": correlation_id,
            "customer_id": customer_id,
            "customer_name": customer_name,
            "items": items,
            "requested_delivery_date": requested_delivery_date,
            "promised_dispatch_date": promised_dispatch_date,
            "customer_po_reference": customer_po_reference,
            "notes": notes}
    result = _safe_post("/api/write/sales-order", body)
    if result is None:
        return {"success": False, "message": "SAP service unavailable; sales order not created."}
    _record_local_doc(result, doc_type="SALES_ORDER", correlation_id=correlation_id,
                      payload={"customer_id": customer_id, "items": items,
                               "promised_dispatch_date": promised_dispatch_date})
    return result


def create_purchase_order(vendor_id: str, vendor_name: str, materials: list[dict],
                          correlation_id: str,
                          linked_so_id: str = "",
                          reason: str = "") -> dict:
    """v2.20 — Create a real PO in SAP. Used for orphan-PO creation when a SO
    has materials with no stock and no inbound PO. Returns dict with the
    SAP-assigned PO number."""
    body = {"correlation_id": correlation_id,
            "vendor_id": vendor_id,
            "vendor_name": vendor_name,
            "materials": materials,
            "linked_so_id": linked_so_id,
            "reason": reason}
    result = _safe_post("/api/write/purchase-order", body)
    if result is None:
        return {"success": False, "message": "SAP service unavailable; purchase order not created."}
    _record_local_doc(result, doc_type="PURCHASE_ORDER", correlation_id=correlation_id,
                      payload={"vendor_id": vendor_id, "vendor_name": vendor_name,
                               "materials": materials, "linked_so_id": linked_so_id})
    return result


def update_po_line_amendment(po_id: str, material_id: str,
                              new_unit_price: str | None,
                              new_delivery_date: str | None,
                              reason: str,
                              correlation_id: str) -> dict:
    """v2.24 — Patch an existing PO line with supplier-amended price + delivery
    date. Returns the SAP service response (which contains the updated PO doc)."""
    body = {"correlation_id": correlation_id,
            "po_id": po_id,
            "material_id": material_id,
            "new_unit_price": str(new_unit_price) if new_unit_price is not None else None,
            "new_delivery_date": new_delivery_date,
            "reason": reason}
    result = _safe_post("/api/write/po-line-amendment", body)
    if result is None:
        return {"success": False, "message": "SAP service unavailable; PO line amendment not applied."}
    return result


def _record_local_doc(sap_response: dict, doc_type: str, correlation_id: str, payload: dict):
    if not sap_response.get("success"):
        return
    from datetime import datetime
    from . import db
    db.insert_sap_document(
        doc_id=sap_response.get("document_id", "UNKNOWN"),
        created_at=sap_response.get("created_at", datetime.utcnow().isoformat()),
        correlation_id=correlation_id,
        payload=payload,
        status=sap_response.get("status", "POSTED"),
        doc_type=doc_type,
    )
