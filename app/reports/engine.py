"""
Hub-side analytical report engine — v2.7.

The architectural property this module embodies: the SAP agent fetches raw
data through bounded queries; THIS module (pure Python, no LLM) joins,
computes, ranks, and formats. The LLM is never in the analytical path —
output is reproducible across runs.

Each report function takes raw data dicts (as returned by mock_sap.bulk_*
helpers) and returns the same shape as a SAP transaction result:

    {
        "title": str,
        "columns": [(key, label), ...],
        "rows": [{key: value, ...}, ...],
        "row_count": int,
        "summary": {...},     # optional aggregates for the UI
        "kind": str,
    }

Reports are deterministic by design. Same input data → identical output.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any


def _to_d(v: Any) -> Decimal:
    """Decimal coercion that survives strings from JSON."""
    if v is None or v == "":
        return Decimal("0")
    if isinstance(v, Decimal):
        return v
    return Decimal(str(v))


# ============================================================
# Report 1: Vendor scorecard
# ============================================================

def run_vendor_scorecard(data: dict) -> dict:
    """Rank vendors by reliability and open commitment exposure.

    Computes per vendor:
      - open POs count
      - total open commitment value (sum of still_to_deliver_qty * net_price)
      - avg PO value
      - on-time rate (from the vendor record)
      - risk flag: on_time_rate < 0.85 AND open_commitment > $50k

    Sorts by total open commitment descending (so big money surfaces first).
    """
    vendors = data.get("vendors", [])
    pos = data.get("purchase_orders", [])

    # Index POs by vendor (SAP service uses 'supplier_id' as the FK)
    by_vendor: dict[str, list] = defaultdict(list)
    for po in pos:
        vid = po.get("supplier_id") or po.get("vendor_id")
        if vid:
            by_vendor[vid].append(po)

    rows = []
    for v in vendors:
        vid = v["vendor_id"]
        vendor_pos = by_vendor.get(vid, [])
        open_pos = [p for p in vendor_pos if _to_d(p.get("still_to_deliver_qty", 0)) > 0]

        open_commitment = sum(
            (_to_d(p.get("still_to_deliver_qty", 0)) * _to_d(p.get("net_price", 0))
             for p in open_pos),
            Decimal("0")
        )
        total_po_value = sum(
            (_to_d(p.get("order_quantity", p.get("order_qty", 0))) * _to_d(p.get("net_price", 0))
             for p in vendor_pos),
            Decimal("0")
        )
        avg_po_value = (total_po_value / len(vendor_pos)) if vendor_pos else Decimal("0")
        on_time_rate = float(v.get("on_time_rate", 0) or 0)
        is_high_risk = on_time_rate < 0.85 and open_commitment > Decimal("50000")

        rows.append({
            "vendor_id": vid,
            "name": v.get("name", ""),
            "country": v.get("country", ""),
            "on_time_rate_pct": int(round(on_time_rate * 100)),
            "open_pos": len(open_pos),
            "total_pos": len(vendor_pos),
            "open_commitment": float(open_commitment.quantize(Decimal("0.01"))),
            "avg_po_value": float(avg_po_value.quantize(Decimal("0.01"))),
            "payment_terms": v.get("payment_terms", ""),
            "risk_flag": "HIGH" if is_high_risk else "—",
            "_sort_key": float(open_commitment),
        })

    rows.sort(key=lambda r: r["_sort_key"], reverse=True)
    for r in rows:
        del r["_sort_key"]

    # Summary tile data
    total_commitment = sum(r["open_commitment"] for r in rows)
    high_risk_count = sum(1 for r in rows if r["risk_flag"] == "HIGH")
    high_risk_commitment = sum(r["open_commitment"] for r in rows if r["risk_flag"] == "HIGH")

    return {
        "title": "Vendor scorecard — reliability + open commitment",
        "kind": "vendor_scorecard",
        "columns": [
            ("vendor_id",        "Vendor"),
            ("name",             "Name"),
            ("on_time_rate_pct", "On-time %"),
            ("open_pos",         "Open POs"),
            ("open_commitment",  "Open commitment ($)"),
            ("avg_po_value",     "Avg PO ($)"),
            ("payment_terms",    "Terms"),
            ("country",          "Country"),
            ("risk_flag",        "Risk"),
        ],
        "rows": rows,
        "row_count": len(rows),
        "summary": {
            "total_vendors": len(rows),
            "total_open_commitment": round(total_commitment, 2),
            "high_risk_vendors": high_risk_count,
            "high_risk_commitment": round(high_risk_commitment, 2),
        },
    }


# ============================================================
# Report 2: Slow-moving stock
# ============================================================

def run_slow_moving_stock(data: dict, threshold_days: int = 90) -> dict:
    """Materials with stock value > $1000 AND no sales in last N days.

    Inputs:
      - materials list
      - stock rows (qty per material+plant+storage_loc)
      - recent_sales_orders (already filtered to last N days)

    Output: one row per material with stock value, sales history, slow-flag.
    """
    materials = data.get("materials", [])
    stock = data.get("stock", [])
    recent_sos = data.get("recent_sales_orders", [])
    cutoff_date = data.get("cutoff_date", "")

    # Total stock per material (use unrestricted_qty as the "available" stock)
    stock_by_material: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    for s in stock:
        mid = s.get("material_id")
        if mid:
            stock_by_material[mid] += _to_d(s.get("unrestricted_qty", s.get("qty_on_hand", 0)))

    # Sales activity per material in recent period (SO uses 'material' as FK)
    sales_by_material: dict[str, dict] = defaultdict(lambda: {"orders": 0, "qty": Decimal("0")})
    for so in recent_sos:
        mid = so.get("material") or so.get("material_id")
        if mid:
            sales_by_material[mid]["orders"] += 1
            sales_by_material[mid]["qty"] += _to_d(
                so.get("order_quantity_item", so.get("order_qty", 0))
            )

    rows = []
    for m in materials:
        mid = m["material_id"]
        qty_on_hand = stock_by_material.get(mid, Decimal("0"))
        if qty_on_hand <= 0:
            continue  # ignore zero-stock materials in this report
        std_cost = _to_d(m.get("standard_cost", 0))
        stock_value = qty_on_hand * std_cost
        sales = sales_by_material.get(mid, {"orders": 0, "qty": Decimal("0")})
        is_slow = stock_value > Decimal("1000") and sales["orders"] == 0

        rows.append({
            "material_id":      mid,
            "description":      m.get("description", ""),
            "material_type":    m.get("material_type", ""),
            "qty_on_hand":      float(qty_on_hand),
            "std_cost":         float(std_cost),
            "stock_value":      float(stock_value.quantize(Decimal("0.01"))),
            "sales_orders":     sales["orders"],
            "sales_qty":        float(sales["qty"]),
            "slow_moving_flag": "SLOW" if is_slow else "—",
            "_sort_key":        (1 if is_slow else 0, float(stock_value)),
        })

    rows.sort(key=lambda r: r["_sort_key"], reverse=True)
    for r in rows:
        del r["_sort_key"]

    slow_count = sum(1 for r in rows if r["slow_moving_flag"] == "SLOW")
    slow_value = sum(r["stock_value"] for r in rows if r["slow_moving_flag"] == "SLOW")
    total_value = sum(r["stock_value"] for r in rows)

    return {
        "title": f"Slow-moving stock — last {threshold_days} days (no sales since {cutoff_date})",
        "kind": "slow_moving_stock",
        "columns": [
            ("material_id",      "Material"),
            ("description",      "Description"),
            ("material_type",    "Type"),
            ("qty_on_hand",      "Stock qty"),
            ("std_cost",         "Std cost"),
            ("stock_value",      "Stock value ($)"),
            ("sales_orders",     "Recent SOs"),
            ("sales_qty",        "Recent qty"),
            ("slow_moving_flag", "Flag"),
        ],
        "rows": rows,
        "row_count": len(rows),
        "summary": {
            "materials_in_stock": len(rows),
            "total_stock_value": round(total_value, 2),
            "slow_moving_count": slow_count,
            "slow_moving_value": round(slow_value, 2),
            "threshold_days": threshold_days,
        },
    }


# ============================================================
# Report 3: Open commitment summary
# ============================================================

def run_open_commitment_summary(data: dict) -> dict:
    """Total $ of open POs, sliced by vendor AND by material group.

    Returns TWO views in one report (rows are tagged with a 'view' field):
      - 'by_vendor': vendor totals
      - 'by_group':  material group totals
    """
    pos = data.get("purchase_orders", [])
    vendors_by_id = {v["vendor_id"]: v for v in data.get("vendors", [])}

    by_vendor: dict[str, dict] = defaultdict(lambda: {
        "open_pos": 0, "open_commitment": Decimal("0"),
        "earliest_delivery": None, "latest_delivery": None,
    })
    by_group: dict[str, dict] = defaultdict(lambda: {
        "open_pos": 0, "open_commitment": Decimal("0"),
    })

    for p in pos:
        commit = _to_d(p.get("still_to_deliver_qty", 0)) * _to_d(p.get("net_price", 0))
        if commit <= 0:
            continue
        vid = p.get("supplier_id") or p.get("vendor_id", "")
        by_vendor[vid]["open_pos"] += 1
        by_vendor[vid]["open_commitment"] += commit
        d = p.get("delivery_date")
        if d:
            cur_min = by_vendor[vid]["earliest_delivery"]
            cur_max = by_vendor[vid]["latest_delivery"]
            if cur_min is None or d < cur_min: by_vendor[vid]["earliest_delivery"] = d
            if cur_max is None or d > cur_max: by_vendor[vid]["latest_delivery"] = d

        grp = p.get("material_group") or p.get("material_group_code", "") or "—"
        by_group[grp]["open_pos"] += 1
        by_group[grp]["open_commitment"] += commit

    vendor_rows = []
    for vid, agg in by_vendor.items():
        vendor_rows.append({
            "view":              "by_vendor",
            "key":               vid,
            "name":              vendors_by_id.get(vid, {}).get("name", vid),
            "open_pos":          agg["open_pos"],
            "open_commitment":   float(agg["open_commitment"].quantize(Decimal("0.01"))),
            "earliest_delivery": agg["earliest_delivery"] or "—",
            "latest_delivery":   agg["latest_delivery"] or "—",
        })
    vendor_rows.sort(key=lambda r: r["open_commitment"], reverse=True)

    group_rows = []
    for grp, agg in by_group.items():
        group_rows.append({
            "view":             "by_group",
            "key":              grp,
            "open_pos":         agg["open_pos"],
            "open_commitment":  float(agg["open_commitment"].quantize(Decimal("0.01"))),
        })
    group_rows.sort(key=lambda r: r["open_commitment"], reverse=True)

    total_commitment = sum(r["open_commitment"] for r in vendor_rows)

    return {
        "title": "Open commitment summary — by vendor and material group",
        "kind": "open_commitment_summary",
        "columns": [],  # this report uses two views, handled in the template
        "rows": [],     # ditto
        "row_count": len(vendor_rows) + len(group_rows),
        "views": {
            "by_vendor": {
                "title": "By vendor",
                "columns": [
                    ("key",               "Vendor"),
                    ("name",              "Name"),
                    ("open_pos",          "Open POs"),
                    ("open_commitment",   "Open commitment ($)"),
                    ("earliest_delivery", "Earliest delivery"),
                    ("latest_delivery",   "Latest delivery"),
                ],
                "rows": vendor_rows,
            },
            "by_group": {
                "title": "By material group",
                "columns": [
                    ("key",             "Group"),
                    ("open_pos",        "Open POs"),
                    ("open_commitment", "Open commitment ($)"),
                ],
                "rows": group_rows,
            },
        },
        "summary": {
            "total_open_pos": sum(r["open_pos"] for r in vendor_rows),
            "total_open_commitment": round(total_commitment, 2),
            "vendors_with_open": len(vendor_rows),
            "groups_with_open": len(group_rows),
        },
    }


# ============================================================
# Catalogue + dispatch
# ============================================================

REPORTS_CATALOGUE = {
    "vendor_scorecard": {
        "name": "Vendor scorecard",
        "description": "Rank vendors by open commitment exposure and on-time reliability. Surfaces high-risk vendors carrying large open positions.",
        "fetch": "vendors_and_pos",
        "runner": run_vendor_scorecard,
    },
    "slow_moving_stock": {
        "name": "Slow-moving stock",
        "description": "Materials with stock on hand but no sales in the last 90 days. Inventory write-down candidates.",
        "fetch": "stock_and_sales",
        "runner": run_slow_moving_stock,
    },
    "open_commitment_summary": {
        "name": "Open commitment summary",
        "description": "Total $ of open POs, sliced by vendor and by material group. Cash flow planning.",
        "fetch": "open_pos",
        "runner": run_open_commitment_summary,
    },
}


def run_report(report_kind: str) -> dict:
    """Dispatch: agent fetches data, engine analyses it."""
    from .. import mock_sap

    if report_kind not in REPORTS_CATALOGUE:
        raise ValueError(f"Unknown report kind: {report_kind}")
    spec = REPORTS_CATALOGUE[report_kind]
    fetch = spec["fetch"]

    if fetch == "vendors_and_pos":
        data = mock_sap.bulk_fetch_vendors_and_pos()
    elif fetch == "stock_and_sales":
        data = mock_sap.bulk_fetch_stock_and_sales()
    elif fetch == "open_pos":
        data = mock_sap.bulk_fetch_open_pos()
    else:
        raise ValueError(f"Unknown fetch type: {fetch}")

    if data.get("sap_unavailable"):
        return {
            "title": spec["name"],
            "kind": report_kind,
            "columns": [],
            "rows": [],
            "row_count": 0,
            "sap_unavailable": True,
        }

    result = spec["runner"](data)
    result["kind"] = report_kind
    return result
