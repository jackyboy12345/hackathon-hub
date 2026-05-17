"""
Mock SAP data generator — fan-business edition.

Generates a connected, realistic-feeling SAP master + transactional dataset
deterministically (fixed random seed). All references between tables are
internally consistent — sales order line items reference real materials and
customers, POs reference real vendors and materials, BOMs reference real
sub-component materials, stock references real plant+storage locations.

Material types (real SAP codes):
  FERT — finished good (a fan you can buy)
  HALB — semi-finished / sub-assembly (used in BOMs only, not sold)
  HAWA — trading good / spare part (used in BOMs AND sold separately)

Generated at module import. Re-run via regenerate() if needed.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Optional


_RNG = random.Random(20260509)  # Fixed seed for repeatable demo data


# =============================================================================
# REFERENCE TABLES — small static lookups
# =============================================================================

PLANTS: dict[str, dict] = {
    "1000": {"plant": "1000", "name": "HQ Warehouse — Brisbane", "country": "AU"},
    "2000": {"plant": "2000", "name": "Manufacturing — Brisbane", "country": "AU"},
    "3000": {"plant": "3000", "name": "Service Centre — Sydney", "country": "AU"},
}

STORAGE_LOCATIONS: list[dict] = [
    # plant 1000 - HQ Warehouse
    {"plant": "1000", "sloc": "0001", "description": "Raw Materials"},
    {"plant": "1000", "sloc": "0002", "description": "Finished Goods"},
    {"plant": "1000", "sloc": "0003", "description": "Returns / RMA"},
    # plant 2000 - Manufacturing
    {"plant": "2000", "sloc": "0001", "description": "Raw Materials"},
    {"plant": "2000", "sloc": "0002", "description": "Work-in-Progress"},
    {"plant": "2000", "sloc": "0003", "description": "Finished Goods"},
    {"plant": "2000", "sloc": "0004", "description": "Quality Hold"},
    # plant 3000 - Service
    {"plant": "3000", "sloc": "0001", "description": "Spare Parts"},
    {"plant": "3000", "sloc": "0002", "description": "Service Returns"},
    {"plant": "3000", "sloc": "0003", "description": "Customer Loaners"},
]


# Material groups (SAP MATKL field)
MATERIAL_GROUPS: dict[str, str] = {
    "FAN-IND": "Fan — Industrial",
    "FAN-COM": "Fan — Commercial",
    "FAN-DOM": "Fan — Domestic",
    "ASM-MOT": "Assembly — Motor",
    "ASM-BLD": "Assembly — Blade",
    "ASM-CTL": "Assembly — Control Unit",
    "PRT-BRG": "Part — Bearings",
    "PRT-CAP": "Part — Capacitors",
    "PRT-SWT": "Part — Switches",
    "PRT-CRD": "Part — Power Cords",
    "PRT-BLD": "Part — Blades (individual)",
    "PRT-GRL": "Part — Grilles & Guards",
    "PRT-MNT": "Part — Mounting Brackets",
    "PRT-RMT": "Part — Remote Controls",
    "PRT-MIS": "Part — Miscellaneous",
}


# =============================================================================
# VENDOR MASTER (LFA1)
# =============================================================================

def _build_vendors() -> dict[str, dict]:
    """25 vendors — all fan-parts suppliers we buy from.

    Two deliberate poor performers preserved for demo richness:
    V00309 Premium Motor Co. (74% on-time) and V00210 Allied Fan Castings
    (78% on-time). Real-world fan manufacturing supply chain:
    motors, bearings, blades, capacitors, switchgear, cabling, frames,
    electronics, sheet metal, fasteners, packaging, freight.
    """
    base = [
        # Motors (the most critical fan component)
        ("V00100", "Aerodyne Motor Works",        0.94),
        ("V00101", "Brisbane Electric Motors",    0.97),
        ("V00102", "Sunshine Coast Motor Supply", 0.91),
        ("V00309", "Premium Motor Co.",           0.74),  # poor performer — demo driver
        # Bearings
        ("V00103", "Kingfisher Bearings Co.",     0.99),
        ("V00301", "Pacific Bearings & Seals",    0.96),
        # Blades / impellers
        ("V00104", "BladeWorks Manufacturing",    0.89),
        ("V00105", "Apex Aluminium Blades",       0.98),
        ("V00210", "Allied Fan Castings",         0.78),  # second poor performer — demo
        # Capacitors / electronics
        ("V00106", "Capacitor Supply Australia",  0.93),
        ("V00107", "Stellar Electronics",         0.82),  # weak performer
        # Switchgear / electrical
        ("V00108", "Northbridge Switchgear",      0.92),
        ("V00109", "PowerCord Australia",         0.97),
        # Frames / sheet metal / cabinets
        ("V00306", "Allied Sheet Metal",          0.85),
        ("V00308", "Continental Steel & Frame",   0.95),
        ("V00310", "ECO-Frame Solutions",         0.90),
        # Plastics / housings
        ("V00302", "QLD Industrial Plastics",     0.94),
        ("V00303", "Polymer Components Pty",      0.91),
        # Fasteners / hardware
        ("V00311", "Velocity Fasteners",          0.92),
        ("V00312", "Nexus Industrial Supply",     0.96),
        # Packaging
        ("V00313", "Brisbane Packaging Co.",      0.88),
        ("V00305", "Coastal Carton Supplies",     0.93),
        # Painting / coating
        ("V00300", "AeroFinish Coatings",         0.93),
        # Freight / logistics
        ("V00304", "FastFreight Logistics",       0.94),
        ("V00307", "Inland Freight Australia",    0.90),
    ]
    out: dict[str, dict] = {}
    for vid, name, on_time in base:
        out[vid] = {
            "vendor_id": vid,
            "name": name,
            "approved": True,
            "on_time_rate": on_time,
            "country": "AU",        # all vendors AU now — local supply chain
            "currency": "AUD",
            "payment_terms": "NET30",
        }
    return out


# =============================================================================
# CUSTOMER MASTER (KNA1)
# =============================================================================

def _build_customers() -> dict[str, dict]:
    """35 customers — fan-industry B2B buyers + retail consumers.

    Two avenues of business:
      1. B2B (30 customers) — distributors, HVAC contractors, retail chains
         that resell our fans, and fan service shops. KYC required per
         AML/CTF Act patterns.
      2. B2C (5 customers) — individuals buying single fans for home use.
         No KYC required (different regulatory regime).

    Three demo triggers preserved on B2B side:
      C00005 Pacific Ventilation Group — KYC expired
      C00204 Discount Fan Outlet       — KYC pending
      C00305 Coastal Air Solutions     — never KYC'd
    """
    # (cid, name, tier, segment, customer_type, kyc_status, ubo_verified,
    #  sanctions_status, pep_status, kyc_verified_date)
    fixtures = [
        # ============================================================
        # B2B — Distributors / wholesalers (resell our fans to end users)
        # ============================================================
        ("C00001", "Brisbane Fan Distributors",        "TIER-A", "distributor", "business",
         "verified", True,  "clear", "clear", "2025-08-14"),
        ("C00002", "Pacific Fan Wholesale",            "TIER-A", "distributor", "business",
         "verified", True,  "clear", "clear", "2025-05-22"),
        ("C00003", "Northern Ventilation Imports",     "LIST",   "distributor", "business",
         "verified", True,  "clear", "clear", "2025-09-01"),
        ("C00004", "QLD Fan & Air Supply Co.",         "TIER-A", "distributor", "business",
         "verified", True,  "clear", "clear", "2025-04-10"),
        # Demo trigger — KYC expired
        ("C00005", "Pacific Ventilation Group",        "TIER-A", "distributor", "business",
         "expired",  True,  "clear", "clear", "2023-11-30"),
        ("C00006", "Sydney Fan & Cooling Trade",       "TIER-B", "distributor", "business",
         "verified", True,  "clear", "clear", "2025-07-18"),
        ("C00007", "Sunshine Coast Fan Imports",       "TIER-A", "distributor", "business",
         "verified", True,  "clear", "clear", "2025-06-05"),
        ("C00008", "WA Industrial Fan Supply",         "TIER-A", "distributor", "business",
         "verified", True,  "clear", "clear", "2025-02-28"),

        # ============================================================
        # B2B — HVAC contractors / ventilation installers
        # ============================================================
        ("C00100", "Cooltech HVAC Services",           "TIER-B", "hvac",        "business",
         "verified", True,  "clear", "clear", "2025-08-30"),
        ("C00101", "Brisbane Ventilation Group",       "TIER-B", "hvac",        "business",
         "verified", True,  "clear", "clear", "2025-10-12"),
        ("C00102", "Climate Control Installations",    "LIST",   "hvac",        "business",
         "verified", True,  "clear", "clear", "2025-03-15"),
        ("C00103", "Premier HVAC Contractors Pty",     "TIER-B", "hvac",        "business",
         "verified", True,  "clear", "clear", "2025-01-20"),
        ("C00104", "Gold Coast Air Conditioning",      "LIST",   "hvac",        "business",
         "verified", True,  "clear", "clear", "2025-06-22"),
        ("C00105", "Outback Cooling Systems",          "LIST",   "hvac",        "business",
         "verified", True,  "clear", "clear", "2025-09-04"),
        ("C00106", "Acme Climate Solutions",           "TIER-B", "hvac",        "business",
         "verified", True,  "clear", "clear", "2025-11-08"),
        ("C00107", "Northern Rivers HVAC Pty",         "LIST",   "hvac",        "business",
         "verified", True,  "clear", "clear", "2025-04-30"),

        # ============================================================
        # B2B — Retail chains buying for resale (bulk-volume desk/ceiling fans)
        # ============================================================
        ("C00200", "Big Discount Home Stores",         "BULK",   "retail_chain","business",
         "verified", True,  "clear", "clear", "2025-08-01"),
        ("C00201", "Variety Mart Australia",           "BULK",   "retail_chain","business",
         "verified", True,  "clear", "clear", "2025-08-01"),
        ("C00202", "Bargain Home Plus",                "BULK",   "retail_chain","business",
         "verified", True,  "clear", "clear", "2025-09-15"),
        ("C00203", "Everyday Discount Stores",         "BULK",   "retail_chain","business",
         "verified", True,  "clear", "clear", "2025-10-20"),
        # Demo trigger — KYC pending
        ("C00204", "Discount Fan Outlet",              "BULK",   "retail_chain","business",
         "pending",  False, "clear", "clear", None),
        ("C00205", "Home Hardware Cooperative",        "TIER-B", "retail_chain","business",
         "verified", True,  "clear", "clear", "2025-07-04"),
        ("C00206", "Coastal Home & Lifestyle",         "BULK",   "retail_chain","business",
         "verified", True,  "clear", "clear", "2025-11-12"),
        ("C00207", "Outdoor Living Co.",               "TIER-B", "retail_chain","business",
         "verified", True,  "clear", "clear", "2025-05-25"),

        # ============================================================
        # B2B — Fan service shops / spare-parts buyers
        # ============================================================
        ("C00300", "Nationwide Fan Service Co.",       "TIER-A", "service",     "business",
         "verified", True,  "clear", "clear", "2025-06-15"),
        ("C00301", "Pro Cooling Repairs",              "TIER-A", "service",     "business",
         "verified", True,  "clear", "clear", "2025-09-22"),
        ("C00302", "Brisbane Industrial Fan Service",  "TIER-B", "service",     "business",
         "verified", True,  "clear", "clear", "2025-08-08"),
        ("C00303", "FixIt Fan Repairs Pty Ltd",        "TIER-A", "service",     "business",
         "verified", True,  "clear", "clear", "2025-10-04"),
        ("C00304", "Allied Fan Service Group",         "TIER-B", "service",     "business",
         "verified", True,  "clear", "clear", "2025-07-19"),
        # Demo trigger — never KYC'd
        ("C00305", "Coastal Air Solutions",            "TIER-A", "service",     "business",
         "none",     False, "clear", "clear", None),

        # ============================================================
        # B2C — Retail consumers (NO KYC required, different regime)
        # ============================================================
        ("C90001", "John Smith (retail)",              "LIST",   "retail",      "consumer",
         "none",     False, "clear", "clear", None),
        ("C90002", "Sarah Chen (retail)",              "LIST",   "retail",      "consumer",
         "none",     False, "clear", "clear", None),
        ("C90003", "Marcus Williams (retail)",         "LIST",   "retail",      "consumer",
         "none",     False, "clear", "clear", None),
        ("C90004", "Priya Patel (retail)",             "LIST",   "retail",      "consumer",
         "none",     False, "clear", "clear", None),
        ("C90005", "Daniel Murphy (retail)",           "LIST",   "retail",      "consumer",
         "none",     False, "clear", "clear", None),
    ]
    out: dict[str, dict] = {}
    for row in fixtures:
        (cid, name, tier, segment, ctype, kyc_status, ubo, sanctions, pep, kyc_date) = row
        # Risk rating computed from KYC profile
        if ctype == "consumer":
            risk = "low"
        elif kyc_status == "verified" and ubo and sanctions == "clear":
            risk = "low"
        elif kyc_status in ("pending", "expired") or not ubo:
            risk = "medium"
        else:
            risk = "high"
        out[cid] = {
            "customer_id": cid,
            "name": name,
            "pricing_tier": tier,
            "segment": segment,
            "customer_type": ctype,           # NEW: business | consumer
            "kyc_status": kyc_status,         # NEW: none | pending | verified | expired
            "kyc_verified_date": kyc_date,    # NEW
            "ubo_verified": ubo,              # NEW: beneficial ownership verified
            "sanctions_status": sanctions,    # NEW: clear | flagged | pending
            "pep_status": pep,                # NEW: clear | pep | family-of-pep
            "risk_rating": risk,              # NEW: low | medium | high
            "ship_in_full": True,  # v2.18: ALL customers ship-in-full by default
            "country": "AU",
            "currency": "AUD",
        }
    return out


# Pricing tier discount factors
PRICING_TIERS: dict[str, Decimal] = {
    "LIST":   Decimal("1.00"),
    "TIER-A": Decimal("0.90"),  # 10% discount
    "TIER-B": Decimal("0.80"),  # 20% discount
    "BULK":   Decimal("0.75"),  # 25% on volume
}


# =============================================================================
# MATERIAL MASTER (MARA / MAKT / MARD)
# =============================================================================

# Templates for generating finished fans (FERT). Each is a "family"; the
# generator instantiates several sizes/tiers from each.
_FAN_FAMILIES = [
    # (family_code, family_name, group, tier, sizes_in_mm, base_cost, list_markup)
    ("IND-AX",  "Industrial Axial Fan",       "FAN-IND", "T1", [800, 1000, 1200, 1500, 1800, 2100, 2400, 2700, 3000],   450, Decimal("2.4")),
    ("IND-CF",  "Industrial Centrifugal Fan", "FAN-IND", "T1", [600, 800, 1000, 1200, 1500, 1800, 2100],                620, Decimal("2.3")),
    ("IND-SMK", "Smoke Extraction Fan",       "FAN-IND", "T1", [800, 1000, 1200, 1500, 1800, 2100, 2400, 2700],         890, Decimal("2.2")),
    ("IND-JET", "Industrial Jet Fan",         "FAN-IND", "T1", [600, 800, 1000, 1200, 1500],                            520, Decimal("2.3")),
    ("HVLS",    "HVLS Ceiling Fan",           "FAN-IND", "T1", [3700, 4300, 4900, 5500, 6100, 6700, 7300],              1850, Decimal("2.1")),
    ("COM-WL",  "Commercial Wall Fan",        "FAN-COM", "T2", [300, 400, 500, 600, 650, 750],                          85, Decimal("2.6")),
    ("COM-PD",  "Commercial Pedestal Fan",    "FAN-COM", "T2", [400, 500, 600, 650, 750, 900],                          110, Decimal("2.5")),
    ("COM-CL",  "Commercial Ceiling Fan",     "FAN-COM", "T2", [900, 1100, 1200, 1400, 1500, 1800],                     130, Decimal("2.5")),
    ("COM-EXT", "Commercial Exhaust Fan",     "FAN-COM", "T2", [200, 300, 400, 500, 600, 750],                          75, Decimal("2.6")),
    ("COM-DCT", "Commercial Duct Fan",        "FAN-COM", "T2", [200, 250, 300, 400, 500],                               95, Decimal("2.5")),
    ("DOM-DSK", "Desk Fan",                   "FAN-DOM", "T3", [150, 200, 250, 300, 400],                               12, Decimal("3.5")),
    ("DOM-TWR", "Tower Fan",                  "FAN-DOM", "T3", [600, 800, 900, 1000, 1100, 1200],                       28, Decimal("3.3")),
    ("DOM-BOX", "Box Fan",                    "FAN-DOM", "T3", [250, 300, 350, 400, 500],                               14, Decimal("3.4")),
    ("DOM-STD", "Standing / Pedestal Fan",    "FAN-DOM", "T3", [350, 400, 450, 500, 600, 650],                          18, Decimal("3.4")),
    ("DOM-WL",  "Domestic Wall Fan",          "FAN-DOM", "T3", [300, 350, 400, 500],                                    16, Decimal("3.5")),
    ("DOM-CL",  "Domestic Ceiling Fan",       "FAN-DOM", "T3", [900, 1100, 1200, 1300, 1400],                           42, Decimal("3.0")),
    ("DOM-USB", "USB / Personal Fan",         "FAN-DOM", "T3", [100, 120, 150, 200],                                    6, Decimal("3.8")),
]

# Sub-assembly templates (HALB) — used in BOMs only, not sold
_SUBASSEMBLY_TEMPLATES = [
    ("MOTOR-AC",   "AC Motor Unit",       "ASM-MOT", [25, 50, 75, 100, 150, 200, 250, 400, 550, 750, 1100, 1500, 2200, 3000], "W"),
    ("MOTOR-DC",   "DC Motor Unit",       "ASM-MOT", [12, 24, 50, 100, 200, 400, 600], "W"),
    ("MOTOR-EC",   "EC Brushless Motor",  "ASM-MOT", [50, 100, 200, 400, 750], "W"),
    ("BLADE-AL",   "Aluminium Blade Assembly", "ASM-BLD", [300, 400, 500, 600, 750, 900, 1200, 1500, 1800, 2100], "mm"),
    ("BLADE-PL",   "Plastic Blade Assembly",   "ASM-BLD", [150, 200, 250, 300, 400, 500, 650, 800], "mm"),
    ("BLADE-FG",   "Fibreglass Blade Assembly","ASM-BLD", [1200, 1500, 1800, 2100, 2400], "mm"),
    ("BLADE-CF",   "Carbon Fibre Blade",       "ASM-BLD", [1800, 2400, 3000, 4900, 6100], "mm"),
    ("CTRL-BSC",   "Basic Speed Controller",   "ASM-CTL", [None], ""),
    ("CTRL-VAR",   "Variable Speed Controller", "ASM-CTL", [None], ""),
    ("CTRL-DIG",   "Digital Speed Controller", "ASM-CTL", [None], ""),
    ("CTRL-SMT",   "Smart IoT Controller",      "ASM-CTL", [None], ""),
    ("CTRL-RMT",   "Remote-Compatible Controller", "ASM-CTL", [None], ""),
    ("FRAME-IND",  "Industrial Frame",          "ASM-CTL", [800, 1200, 1500, 1800, 2100, 2400], "mm"),
    ("FRAME-COM",  "Commercial Frame",          "ASM-CTL", [300, 400, 500, 600, 800, 1000], "mm"),
    ("FRAME-DOM",  "Domestic Frame",            "ASM-CTL", [200, 300, 400, 500], "mm"),
    ("HOUSING",    "Motor Housing",             "ASM-CTL", ["S", "M", "L", "XL"], ""),
]

# Spare-part templates (HAWA) — used in BOMs AND sold
_SPARE_PART_TEMPLATES = [
    # (code_prefix, name, group, sizes_or_variants, unit_label, base_cost, salable_pct)
    ("BEARING-",     "Ball Bearing",            "PRT-BRG", [5, 8, 10, 12, 15, 17, 20, 22, 25, 28, 30, 35, 40, 45, 50, 60, 75, 90], "mm",  8,  1.0),
    ("BEARING-SLD-", "Sleeve Bearing",          "PRT-BRG", [10, 15, 20, 25, 30], "mm",                                                   6,  1.0),
    ("CAP-",         "Capacitor",               "PRT-CAP", ["1.0uF", "1.5uF", "2.0uF", "2.5uF", "3.0uF", "4uF", "5uF", "6uF", "8uF", "10uF", "12uF", "16uF", "20uF", "25uF", "30uF"], "",  4, 1.0),
    ("CAP-START",    "Start Capacitor",         "PRT-CAP", ["50uF", "75uF", "100uF", "150uF"], "",                                       12, 1.0),
    ("SWITCH-3SP",   "3-Speed Switch",          "PRT-SWT", [None], "",                                                                   6,  1.0),
    ("SWITCH-VAR",   "Variable Speed Switch",   "PRT-SWT", [None], "",                                                                   14, 1.0),
    ("SWITCH-RC",    "Remote-Capable Switch",   "PRT-SWT", [None], "",                                                                   22, 1.0),
    ("SWITCH-IO",    "On/Off Switch",           "PRT-SWT", [None], "",                                                                   3,  1.0),
    ("SWITCH-PUL",   "Pull-Chain Switch",       "PRT-SWT", [None], "",                                                                   5,  1.0),
    ("CORD-AU",      "Power Cord — AU plug",    "PRT-CRD", [1.5, 2.0, 2.5, 3.0], "m",                                                    9,  1.0),
    ("CORD-IND",     "Industrial Power Cord",   "PRT-CRD", [3.0, 5.0, 7.5, 10.0, 15.0], "m",                                             28, 1.0),
    ("CORD-EXT",     "Extension Cord",          "PRT-CRD", [3.0, 5.0, 10.0], "m",                                                        18, 1.0),
    ("BLADE-",       "Replacement Blade",       "PRT-BLD", [150, 200, 250, 300, 400, 500, 600, 750, 900, 1200, 1500, 1800], "mm",        12, 0.7),
    ("BLADE-WD",     "Wooden Blade",            "PRT-BLD", [900, 1100, 1200, 1400], "mm",                                                28, 1.0),
    ("BLADE-MT",     "Metal Replacement Blade", "PRT-BLD", [400, 600, 900, 1200, 1500], "mm",                                            22, 1.0),
    ("GRILLE-",      "Wire Grille / Guard",     "PRT-GRL", [200, 300, 400, 500, 600, 750, 900, 1200], "mm",                              8,  0.6),
    ("GRILLE-MSH",   "Mesh Guard",              "PRT-GRL", [300, 500, 750, 1000], "mm",                                                  10, 0.7),
    ("MOUNT-WL",     "Wall Mount Bracket",      "PRT-MNT", ["S", "M", "L"], "",                                                          16, 1.0),
    ("MOUNT-CL",     "Ceiling Mount Bracket",   "PRT-MNT", ["S", "M", "L"], "",                                                          18, 1.0),
    ("MOUNT-PD",     "Pedestal Stand",          "PRT-MNT", ["S", "M", "L"], "",                                                          24, 0.8),
    ("MOUNT-DUC",    "Duct Mount",              "PRT-MNT", ["S", "M", "L"], "",                                                          22, 0.9),
    ("REMOTE-BSC",   "Basic Remote Control",    "PRT-RMT", [None], "",                                                                   18, 1.0),
    ("REMOTE-SMT",   "Smart Remote (App)",      "PRT-RMT", [None], "",                                                                   42, 1.0),
    ("REMOTE-WALL",  "Wall-Mount Remote",       "PRT-RMT", [None], "",                                                                   28, 1.0),
    ("FUSE-",        "Fuse",                    "PRT-MIS", ["0.5A", "1A", "2A", "3.15A", "5A", "6.3A", "10A", "15A"], "",                2,  1.0),
    ("SCREW-SET-",   "Screw Set",               "PRT-MIS", ["XS", "S", "M", "L", "XL"], "",                                              5,  0.6),
    ("WIRE-",        "Internal Wiring Harness", "PRT-MIS", ["short", "med", "long", "ind"], "",                                          12, 0.5),
    ("LUBE",         "Bearing Lubricant",       "PRT-MIS", [None], "",                                                                   7,  1.0),
    ("FILTER-",      "Air Filter Insert",       "PRT-MIS", ["XS", "S", "M", "L", "XL"], "",                                              11, 1.0),
    ("BELT-",        "Drive Belt",              "PRT-MIS", ["A28", "A30", "A33", "A35", "A38", "A40", "A45", "A50"], "",                 9,  0.9),
    ("PULLEY-",      "Drive Pulley",            "PRT-MIS", [40, 50, 60, 75, 90, 100, 125], "mm",                                         14, 0.9),
    ("ORING-",       "O-Ring Seal",             "PRT-MIS", [10, 15, 20, 25, 30, 40, 50], "mm",                                           1,  1.0),
    ("HUB-",         "Blade Hub",               "PRT-MIS", ["S", "M", "L"], "",                                                          15, 0.9),
    ("CWGT-",        "Counterweight",           "PRT-MIS", [50, 100, 150, 200], "g",                                                     6,  1.0),
    ("PLATE-MNT",    "Mounting Plate",          "PRT-MIS", ["S", "M", "L"], "",                                                          18, 1.0),
    ("SENSOR-RPM",   "RPM Speed Sensor",        "PRT-MIS", [None], "",                                                                   24, 1.0),
    ("SENSOR-TMP",   "Thermistor / Temp Sensor","PRT-MIS", [None], "",                                                                   12, 1.0),
    ("HSINK",        "Heat Sink",               "PRT-MIS", ["S", "M", "L"], "",                                                          18, 0.7),
    ("DISPLAY-LCD",  "LCD Display Module",      "PRT-MIS", [None], "",                                                                   34, 1.0),
    ("CABLE-USB",    "USB Cable Assembly",      "PRT-MIS", [0.5, 1.0, 1.5, 2.0], "m",                                                    7,  1.0),
    ("CABLE-PWR",    "Power Cable Assembly",    "PRT-MIS", [0.5, 1.0, 1.5], "m",                                                         8,  0.7),
    ("MOTOR-MNT",    "Motor Mounting Bracket",  "PRT-MIS", ["S", "M", "L", "XL"], "",                                                    21, 0.9),
    ("RUBBER-FT",    "Rubber Foot",             "PRT-MIS", ["S", "M", "L"], "",                                                          2,  1.0),
    ("LABEL-",       "Product Label / Plate",   "PRT-MIS", ["DOM", "COM", "IND"], "",                                                    1,  0.0),
    ("MANUAL-",      "User Manual",             "PRT-MIS", ["DOM", "COM", "IND"], "",                                                    1,  0.0),
]


def _build_materials() -> dict[str, dict]:
    """Generate ~370 materials across FERT, HALB, HAWA with SAP-realistic
    8-digit numeric material IDs (starting at 10000001 and counting up).

    Real-world SAP material numbers are commonly 8-digit numerics in this
    range. Descriptions carry the human-readable name; the numeric ID is
    what appears in tables, POs, sales orders, and deliveries (matching how
    a procurement person would actually read SAP).
    """
    materials: dict[str, dict] = {}
    next_id = 10_000_001  # 8-digit material number counter

    # ---- Finished goods (FERT) ----
    for fam_code, fam_name, group, tier, sizes, base_cost, markup in _FAN_FAMILIES:
        for size in sizes:
            mat_id = f"{next_id:08d}"
            next_id += 1
            size_factor = Decimal(size) / Decimal(sizes[0])
            cost = (Decimal(base_cost) * size_factor).quantize(Decimal("0.01"))
            list_price = (cost * markup).quantize(Decimal("0.01"))
            materials[mat_id] = {
                "material_id": mat_id,
                "description": f"{fam_name} {size}mm" + (f" {tier}" if tier != "T3" else ""),
                "material_type": "FERT",
                "material_group": group,
                "base_unit": "EA",
                "tier": tier,
                "standard_cost": cost,
                "list_price": list_price,
                "currency": "AUD",
                "preferred_vendor_id": None,
                "is_subcomponent": False,
                "salable": True,
                "size_mm": size,
                "_family_code": fam_code,  # internal hint for BOMs to find related sub-assemblies
            }

    # ---- Sub-assemblies (HALB) ----
    for code_prefix, name, group, variants, unit_label in _SUBASSEMBLY_TEMPLATES:
        for v in variants:
            mat_id = f"{next_id:08d}"
            next_id += 1
            desc = f"{name} {v}{unit_label}" if v is not None else name
            base = 25 if "MOTOR" in code_prefix else (15 if "BLADE" in code_prefix else (40 if "CTRL" in code_prefix else 30))
            if v and isinstance(v, int):
                base = base * (v / 100)
            cost = Decimal(str(round(base + _RNG.uniform(-3, 8), 2)))
            preferred = _RNG.choice(["V00301", "V00302", "V00303", "V00309"])
            materials[mat_id] = {
                "material_id": mat_id,
                "description": desc,
                "material_type": "HALB",
                "material_group": group,
                "base_unit": "EA",
                "tier": None,
                "standard_cost": cost,
                "list_price": None,
                "currency": "AUD",
                "preferred_vendor_id": preferred,
                "is_subcomponent": True,
                "salable": False,
                "size_mm": v if isinstance(v, int) else None,
                "_subassembly_code": code_prefix,  # internal hint for BOM grouping
            }

    # ---- Spare parts (HAWA) ----
    for code_prefix, name, group, variants, unit_label, base_cost, salable_pct in _SPARE_PART_TEMPLATES:
        for v in variants:
            mat_id = f"{next_id:08d}"
            next_id += 1
            desc = f"{name} {v}{unit_label}".strip() if v is not None else name
            cost = Decimal(str(round(base_cost + _RNG.uniform(-base_cost*0.2, base_cost*0.4), 2)))
            list_price = (cost * Decimal("2.5")).quantize(Decimal("0.01"))
            preferred = _RNG.choice(["V00103", "V00301", "V00107", "V00308", "V00311"])
            salable = _RNG.random() < salable_pct
            materials[mat_id] = {
                "material_id": mat_id,
                "description": desc,
                "material_type": "HAWA",
                "material_group": group,
                "base_unit": "EA",
                "tier": None,
                "standard_cost": cost,
                "list_price": list_price if salable else None,
                "currency": "AUD",
                "preferred_vendor_id": preferred,
                "is_subcomponent": True,
                "salable": salable,
                "size_mm": v if isinstance(v, int) else None,
                "_spare_code": code_prefix,  # internal hint
            }

    return materials


# =============================================================================
# BILL OF MATERIALS (STKO/STPO)
# =============================================================================

def _build_boms(materials: dict[str, dict]) -> dict[str, list[dict]]:
    """For each FERT material, build a BOM of HALB + HAWA components.

    Industrial fans get bigger BOMs (10-15 components).
    Commercial fans get medium BOMs (6-9 components).
    Domestic fans get small BOMs (3-5 components).
    """
    boms: dict[str, list[dict]] = {}

    halb_motors = [m for m in materials.values() if m["material_type"] == "HALB" and "MOTOR" in m.get("_subassembly_code", "")]
    halb_blades = [m for m in materials.values() if m["material_type"] == "HALB" and "BLADE" in m.get("_subassembly_code", "")]
    halb_ctrls = [m for m in materials.values() if m["material_type"] == "HALB" and "CTRL" in m.get("_subassembly_code", "")]
    halb_frames = [m for m in materials.values() if m["material_type"] == "HALB" and "FRAME" in m["material_id"]]
    hawa_bearings = [m for m in materials.values() if m["material_type"] == "HAWA" and "BEARING" in m["material_id"]]
    hawa_caps = [m for m in materials.values() if m["material_type"] == "HAWA" and "CAP-" in m["material_id"]]
    hawa_switches = [m for m in materials.values() if m["material_type"] == "HAWA" and "SWITCH" in m["material_id"]]
    hawa_cords = [m for m in materials.values() if m["material_type"] == "HAWA" and "CORD" in m["material_id"]]
    hawa_grilles = [m for m in materials.values() if m["material_type"] == "HAWA" and "GRILLE" in m["material_id"]]
    hawa_mounts = [m for m in materials.values() if m["material_type"] == "HAWA" and "MOUNT" in m["material_id"]]
    hawa_remotes = [m for m in materials.values() if m["material_type"] == "HAWA" and "REMOTE" in m["material_id"]]
    hawa_misc = [m for m in materials.values() if m["material_type"] == "HAWA" and m["material_group"] == "PRT-MIS"]

    finished = [m for m in materials.values() if m["material_type"] == "FERT"]

    for fert in finished:
        is_industrial = fert["material_group"] == "FAN-IND"
        is_commercial = fert["material_group"] == "FAN-COM"

        bom: list[dict] = []
        item_no = 10

        # Always 1 motor
        if halb_motors:
            mtr = _RNG.choice(halb_motors)
            bom.append({"item_no": item_no, "component_id": mtr["material_id"],
                        "description": mtr["description"], "quantity": 1, "unit": "EA",
                        "component_type": "HALB"})
            item_no += 10

        # Blade assembly
        if halb_blades:
            bld = _RNG.choice(halb_blades)
            bom.append({"item_no": item_no, "component_id": bld["material_id"],
                        "description": bld["description"], "quantity": 1, "unit": "EA",
                        "component_type": "HALB"})
            item_no += 10

        # Control unit (only commercial+industrial)
        if (is_industrial or is_commercial) and halb_ctrls:
            ctrl = _RNG.choice(halb_ctrls)
            bom.append({"item_no": item_no, "component_id": ctrl["material_id"],
                        "description": ctrl["description"], "quantity": 1, "unit": "EA",
                        "component_type": "HALB"})
            item_no += 10

        # Frame (industrial only)
        if is_industrial and halb_frames:
            frm = _RNG.choice(halb_frames)
            bom.append({"item_no": item_no, "component_id": frm["material_id"],
                        "description": frm["description"], "quantity": 1, "unit": "EA",
                        "component_type": "HALB"})
            item_no += 10

        # Bearings — 2 for industrial, 1 for others
        if hawa_bearings:
            brg = _RNG.choice(hawa_bearings)
            qty = 2 if is_industrial else 1
            bom.append({"item_no": item_no, "component_id": brg["material_id"],
                        "description": brg["description"], "quantity": qty, "unit": "EA",
                        "component_type": "HAWA"})
            item_no += 10

        # Capacitor (most fans need one)
        if hawa_caps and _RNG.random() < 0.85:
            cap = _RNG.choice(hawa_caps)
            bom.append({"item_no": item_no, "component_id": cap["material_id"],
                        "description": cap["description"], "quantity": 1, "unit": "EA",
                        "component_type": "HAWA"})
            item_no += 10

        # Switch (commercial+industrial)
        if (is_industrial or is_commercial) and hawa_switches:
            sw = _RNG.choice(hawa_switches)
            bom.append({"item_no": item_no, "component_id": sw["material_id"],
                        "description": sw["description"], "quantity": 1, "unit": "EA",
                        "component_type": "HAWA"})
            item_no += 10

        # Cord
        if hawa_cords:
            crd = _RNG.choice([c for c in hawa_cords if "IND" in c["material_id"]] if is_industrial else hawa_cords)
            bom.append({"item_no": item_no, "component_id": crd["material_id"],
                        "description": crd["description"], "quantity": 1, "unit": "EA",
                        "component_type": "HAWA"})
            item_no += 10

        # Industrial-only extras
        if is_industrial:
            if hawa_grilles:
                g = _RNG.choice(hawa_grilles)
                bom.append({"item_no": item_no, "component_id": g["material_id"],
                            "description": g["description"], "quantity": 1, "unit": "EA",
                            "component_type": "HAWA"})
                item_no += 10
            if hawa_misc:
                # add a couple of misc parts
                for _ in range(_RNG.randint(2, 4)):
                    msc = _RNG.choice(hawa_misc)
                    bom.append({"item_no": item_no, "component_id": msc["material_id"],
                                "description": msc["description"],
                                "quantity": _RNG.randint(1, 4), "unit": "EA",
                                "component_type": "HAWA"})
                    item_no += 10

        # Remote (some commercial + most industrial)
        if (is_industrial or (is_commercial and _RNG.random() < 0.4)) and hawa_remotes:
            rmt = _RNG.choice(hawa_remotes)
            bom.append({"item_no": item_no, "component_id": rmt["material_id"],
                        "description": rmt["description"], "quantity": 1, "unit": "EA",
                        "component_type": "HAWA"})
            item_no += 10

        # Mount (commercial+industrial frequently)
        if (is_industrial or is_commercial) and hawa_mounts and _RNG.random() < 0.6:
            mnt = _RNG.choice(hawa_mounts)
            bom.append({"item_no": item_no, "component_id": mnt["material_id"],
                        "description": mnt["description"], "quantity": 1, "unit": "EA",
                        "component_type": "HAWA"})
            item_no += 10

        boms[fert["material_id"]] = bom

    return boms


# =============================================================================
# STOCK (MARD / MBEW)
# =============================================================================

def _build_stock(materials: dict[str, dict]) -> list[dict]:
    """Build per-material per-plant per-storage-location stock rows."""
    rows: list[dict] = []

    for mat_id, m in materials.items():
        # Decide which plants/storage locations carry this material
        if m["material_type"] == "FERT":
            # Finished goods at HQ + Manufacturing finished-goods + Service Centre
            placements = [("1000", "0002"), ("2000", "0003"), ("3000", "0001")]
        elif m["material_type"] == "HALB":
            # Sub-assemblies in Manufacturing only
            placements = [("2000", "0002")]
        else:
            # Spare parts: HQ + Service Centre
            placements = [("1000", "0001"), ("3000", "0001")]
            # ~30% also in manufacturing
            if _RNG.random() < 0.3:
                placements.append(("2000", "0001"))

        for plant, sloc in placements:
            unrestricted = _RNG.randint(0, 200) if m["material_type"] != "FERT" else _RNG.randint(0, 30)
            in_transit = _RNG.randint(0, 20) if _RNG.random() < 0.2 else 0
            blocked = _RNG.randint(0, 10) if _RNG.random() < 0.05 else 0
            restricted = _RNG.randint(0, 15) if _RNG.random() < 0.1 else 0

            cost = m["standard_cost"]
            rows.append({
                "material_id": mat_id,
                "material_description": m["description"],
                "plant": plant,
                "storage_location": sloc,
                "storage_loc_description": next(
                    (s["description"] for s in STORAGE_LOCATIONS
                     if s["plant"] == plant and s["sloc"] == sloc), ""),
                "base_unit": m["base_unit"],
                "unrestricted_qty": unrestricted,
                "value_unrestricted": (Decimal(unrestricted) * cost).quantize(Decimal("0.01")),
                "transit_transfer_qty": in_transit,
                "value_transit_transfer": (Decimal(in_transit) * cost).quantize(Decimal("0.01")),
                "restricted_qty": restricted,
                "value_restricted": (Decimal(restricted) * cost).quantize(Decimal("0.01")),
                "blocked_qty": blocked,
                "value_blocked": (Decimal(blocked) * cost).quantize(Decimal("0.01")),
                "currency": m["currency"],
                "material_type": m["material_type"],
                "material_group": m["material_group"],
            })

    return rows


# =============================================================================
# SALES ORDERS (VBAK/VBAP) AND DELIVERIES (LIKP/LIPS)
# =============================================================================

def _build_sales_orders(materials: dict[str, dict],
                        customers: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    """Generate ~500 sales order line items + ~300 corresponding delivery rows.

    Returns (sales_orders, deliveries).
    """
    sales: list[dict] = []
    deliveries: list[dict] = []

    salable_mats = {mid: m for mid, m in materials.items() if m["salable"]}
    ferts = [m for m in salable_mats.values() if m["material_type"] == "FERT"]
    spares = [m for m in salable_mats.values() if m["material_type"] == "HAWA"]

    today = date(2026, 5, 9)
    so_counter = 4500000  # SO numbers: 4500001234 style

    customer_list = list(customers.values())

    # Generate ~500 line items
    for _ in range(500):
        # Pick a customer; their segment biases what they buy
        cust = _RNG.choice(customer_list)
        if cust["segment"] == "industrial":
            mat = _RNG.choice([m for m in ferts if m["material_group"] == "FAN-IND"]
                              + _RNG.sample(spares, min(8, len(spares))))
        elif cust["segment"] == "commercial":
            mat = _RNG.choice([m for m in ferts if m["material_group"] == "FAN-COM"]
                              + _RNG.sample(spares, min(5, len(spares))))
        elif cust["segment"] == "bulk":
            # bulk customers buy domestic fans only, big quantities
            mat = _RNG.choice([m for m in ferts if m["material_group"] == "FAN-DOM"])
        else:  # service
            mat = _RNG.choice(spares + [m for m in ferts if m["material_group"] != "FAN-DOM"])

        so_counter += 1
        so_number = str(so_counter)

        # Quantity
        if cust["segment"] == "bulk":
            qty = _RNG.choice([100, 250, 500, 1000])
        elif cust["segment"] == "service":
            qty = _RNG.randint(1, 12)
        else:
            qty = _RNG.randint(1, 10) if mat["material_type"] == "FERT" else _RNG.randint(1, 30)

        # Pricing
        list_price = mat["list_price"] or Decimal("0")
        tier_factor = PRICING_TIERS.get(cust["pricing_tier"], Decimal("1.0"))
        net_price = (list_price * tier_factor).quantize(Decimal("0.01"))
        net_value = (net_price * Decimal(qty)).quantize(Decimal("0.01"))

        # Document date — distributed across last ~120 days
        days_ago = _RNG.randint(0, 120)
        doc_date = today - timedelta(days=days_ago)
        material_avail_date = doc_date + timedelta(days=_RNG.randint(2, 14))
        delivery_date = material_avail_date + timedelta(days=_RNG.randint(1, 7))

        plant = _RNG.choice(["1000", "2000"])
        sloc = "0002" if plant == "1000" else "0003"

        # Delivery / shipment status
        # Older SOs are mostly completed; recent ones are pending or in-transit
        if days_ago > 30:
            delivery_status = _RNG.choices(
                ["A", "B", "C"], weights=[0.05, 0.10, 0.85], k=1)[0]  # A=Not delivered, B=Partial, C=Fully delivered
        elif days_ago > 7:
            delivery_status = _RNG.choices(
                ["A", "B", "C"], weights=[0.20, 0.30, 0.50], k=1)[0]
        else:
            delivery_status = _RNG.choices(
                ["A", "B", "C"], weights=[0.60, 0.30, 0.10], k=1)[0]

        confirmed_qty = qty if delivery_status != "A" else 0

        billing_block = "" if _RNG.random() > 0.05 else "01"
        delivery_block = "" if _RNG.random() > 0.04 else "01"

        sales.append({
            "sales_document": so_number,
            "sales_document_item": "10",
            "sales_document_type": "OR",
            "sales_document_type_desc": "Standard Order",
            "customer_reference": f"PO-{cust['customer_id'][1:]}-{_RNG.randint(1000, 9999)}",
            "sold_to_party": cust["customer_id"],
            "sold_to_party_name": cust["name"],
            "ship_to_party": cust["customer_id"],
            "ship_to_party_name": cust["name"],
            "material": mat["material_id"],
            "material_description": mat["description"],
            "material_avail_date": material_avail_date.isoformat(),
            "delivery_date": delivery_date.isoformat(),
            "order_quantity_schedule": qty,
            "confirmed_quantity_schedule": confirmed_qty,
            "order_quantity_item": qty,
            "sales_unit": "EA",
            "net_value_item": net_value,
            "net_price": net_price,
            "document_currency": cust["currency"],
            "exchange_rate": Decimal("1.0"),
            "pricing_unit": 1,
            "schedule_line_number": "1",
            "storage_location": sloc,
            "plant": plant,
            "created_by": _RNG.choice(["JLAWR", "MSMITH", "AKHAN", "RPATEL"]),
            "created_on": doc_date.isoformat(),
            "document_date": doc_date.isoformat(),
            "reason_for_rejection": "",
            "division_name": "Industrial" if cust["segment"] == "industrial" else "General",
            "billing_block_desc": "Pricing review" if billing_block else "",
            "delivery_block_desc": "Credit hold" if delivery_block else "",
            "overall_delivery_status": delivery_status,
            "overall_delivery_status_desc": {
                "A": "Not delivered",
                "B": "Partially delivered",
                "C": "Fully delivered",
            }[delivery_status],
            "goods_issue_date": (delivery_date.isoformat()
                                 if delivery_status == "C"
                                 else ""),
        })

        # Generate delivery doc if not "Not delivered"
        if delivery_status in ("B", "C"):
            del_qty = qty if delivery_status == "C" else int(qty * _RNG.uniform(0.3, 0.8))
            picking_qty = del_qty
            actual_qty = del_qty if delivery_status == "C" else 0
            picking_status = "C" if delivery_status == "C" else "B"
            gm_status = "C" if delivery_status == "C" else "B"
            processing_status = "C" if delivery_status == "C" else "B"

            deliveries.append({
                "delivery": str(80000000 + len(deliveries) + 1),
                "ship_to_party_name": cust["name"],
                "ship_to_party": cust["customer_id"],
                "sold_to_party": cust["customer_id"],
                "purchasing_document": so_number,
                "item": "10",
                "material": mat["material_id"],
                "item_description": mat["description"],
                "delivery_quantity": del_qty,
                "picking_quantity": picking_qty,
                "actual_delivery_qty": actual_qty,
                "created_by": _RNG.choice(["JLAWR", "MSMITH", "AKHAN", "RPATEL"]),
                "storage_location": sloc,
                "material_avail_date": material_avail_date.isoformat(),
                "delivery_date_from": delivery_date.isoformat(),
                "delivery_date_to": delivery_date.isoformat(),
                "actual_gds_mvmnt_date": (delivery_date.isoformat()
                                          if delivery_status == "C" else ""),
                "billing_block": billing_block,
                "goods_movement_status": gm_status,
                "goods_movement_status_desc": {
                    "A": "Not started", "B": "Partially processed", "C": "Completed"
                }[gm_status],
                "picking_status": picking_status,
                "picking_status_desc": {
                    "A": "Not picked", "B": "Partially picked", "C": "Fully picked"
                }[picking_status],
                "processing_status": processing_status,
                "processing_status_desc": {
                    "A": "Not started", "B": "In process", "C": "Completed"
                }[processing_status],
                "plant": plant,
            })

    return sales, deliveries


# =============================================================================
# PURCHASE ORDERS (EKKO/EKPO)
# =============================================================================

def _build_purchase_orders(materials: dict[str, dict],
                           vendors: dict[str, dict]) -> list[dict]:
    """Generate ~400 PO line items, mostly for HALB/HAWA components."""
    pos: list[dict] = []
    today = date(2026, 5, 9)
    po_counter = 4500070000

    purchasable = [m for m in materials.values()
                   if m["material_type"] in ("HALB", "HAWA")
                   and m.get("preferred_vendor_id")]

    for _ in range(400):
        mat = _RNG.choice(purchasable)
        vendor = vendors[mat["preferred_vendor_id"]]
        po_counter += 1
        po_number = "PO" + str(po_counter)[-8:]

        qty = _RNG.choice([10, 25, 50, 100, 250, 500])
        net_price = mat["standard_cost"]
        net_value = (net_price * Decimal(qty)).quantize(Decimal("0.01"))

        days_ago = _RNG.randint(0, 90)
        doc_date = today - timedelta(days=days_ago)
        delivery_date = doc_date + timedelta(days=_RNG.randint(7, 35))

        # Delivery progress
        if delivery_date < today:
            # Past due. Vendor on-time rate biases whether it actually delivered.
            on_time = vendor["on_time_rate"]
            if _RNG.random() < on_time:
                qty_delivered = qty
                still_to_deliver_qty = 0
            else:
                qty_delivered = int(qty * _RNG.uniform(0.0, 0.7))
                still_to_deliver_qty = qty - qty_delivered
        else:
            # Future delivery
            qty_delivered = 0
            still_to_deliver_qty = qty

        still_to_deliver_value = (net_price * Decimal(still_to_deliver_qty)).quantize(Decimal("0.01"))
        still_to_invoice_qty = max(0, qty_delivered - 0)

        plant = _RNG.choice(["1000", "2000"])
        sloc = "0001"

        pos.append({
            "purchasing_document": po_number,
            "item": "10",
            "purchasing_doc_type": "NB",
            "purchasing_group": _RNG.choice(["P01", "P02", "P03"]),
            "document_date": doc_date.isoformat(),
            "supplier_id": vendor["vendor_id"],
            "supplier_name": vendor["name"],
            "material": mat["material_id"],
            "short_text": mat["description"],
            "order_quantity": qty,
            "order_unit": "EA",
            "currency": vendor["currency"],
            "net_price": net_price,
            "net_order_value": net_value,
            "still_to_deliver_qty": still_to_deliver_qty,
            "still_to_deliver_value": still_to_deliver_value,
            "delivery_date": delivery_date.isoformat(),
            "qty_delivered": qty_delivered,
            "outline_agreement": "",
            "material_group": mat["material_group"],
            "purchase_requisition": f"PR{po_counter - 50000:08d}",
            "stat_rel_del_date": delivery_date.isoformat(),
            "storage_location": sloc,
            "plant": plant,
            "still_to_invoice_qty": still_to_invoice_qty,
            "acct_assignment_cat": "",
            "deletion_indicator": "",
            "status": "RELEASED" if days_ago > 0 else "PENDING_RELEASE",
        })

    return pos


# =============================================================================
# DATA SINGLETON — built once on import
# =============================================================================

@dataclass
class SAPData:
    materials: dict[str, dict] = field(default_factory=dict)
    vendors: dict[str, dict] = field(default_factory=dict)
    customers: dict[str, dict] = field(default_factory=dict)
    boms: dict[str, list[dict]] = field(default_factory=dict)
    stock: list[dict] = field(default_factory=list)
    sales_orders: list[dict] = field(default_factory=list)
    deliveries: list[dict] = field(default_factory=list)
    purchase_orders: list[dict] = field(default_factory=list)


def regenerate() -> SAPData:
    global _RNG
    _RNG = random.Random(20260509)  # reset seed for repeatability
    materials = _build_materials()
    vendors = _build_vendors()
    customers = _build_customers()
    boms = _build_boms(materials)
    stock = _build_stock(materials)
    sales_orders, deliveries = _build_sales_orders(materials, customers)
    purchase_orders = _build_purchase_orders(materials, vendors)
    return SAPData(
        materials=materials, vendors=vendors, customers=customers,
        boms=boms, stock=stock, sales_orders=sales_orders,
        deliveries=deliveries, purchase_orders=purchase_orders,
    )


# Built once at import; can be regenerated via regenerate()
DATA: SAPData = regenerate()
