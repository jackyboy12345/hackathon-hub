"""
KYC compliance catalogues — v2.8.

The hub doesn't *do* KYC. The hub *recognises when KYC is required* and the
policy engine emits a work item with the required document list. Real KYC
happens off-system; once documents are received, a reviewer marks the case
complete.

This module is pure Python — no LLM, no SAP calls. It's a static catalogue
keyed by compliance tier.

Modelled on the Australian AML/CTF Act 2006 / AUSTRAC framework patterns.
We are NOT claiming AUSTRAC compliance; we use the framework's terminology
because it's recognisable to enterprise compliance audiences.
"""

# Standard Customer Due Diligence — required for any B2B sale to a non-verified customer
STANDARD_CDD = [
    {"code": "abn_cert",          "name": "ABN / Business Registration Certificate",
     "category": "identity",      "mandatory": True},
    {"code": "director_id",       "name": "Director ID Verification",
     "category": "identity",      "mandatory": True},
    {"code": "sanctions_screen",  "name": "Sanctions Screening Result",
     "category": "screening",     "mandatory": True},
]

# Enhanced Customer Due Diligence — required when value > $100k OR risk indicators present
ENHANCED_CDD = STANDARD_CDD + [
    {"code": "ubo_declaration",   "name": "Beneficial Ownership (UBO) Declaration",
     "category": "ownership",     "mandatory": True},
    {"code": "source_of_funds",   "name": "Source of Funds Declaration",
     "category": "ownership",     "mandatory": True},
    {"code": "trading_history",   "name": "Trading History (3 years)",
     "category": "ownership",     "mandatory": True},
    {"code": "pep_screen",        "name": "Politically Exposed Person (PEP) Screening",
     "category": "screening",     "mandatory": True},
    {"code": "adverse_media",     "name": "Adverse Media Check",
     "category": "screening",     "mandatory": True},
]


def required_documents_for(cdd_tier: str) -> list[dict]:
    """Return required documents list for a given CDD tier."""
    if cdd_tier == "enhanced_cdd":
        return ENHANCED_CDD
    if cdd_tier == "standard_cdd":
        return STANDARD_CDD
    return []


# Threshold (in AUD) above which Enhanced CDD is required
EDD_THRESHOLD_AUD = 100_000

# Threshold (in AUD) above which transactions are flagged for monitoring
# (TTR-equivalent — Threshold Transaction Reporting pattern)
TTR_FLAG_THRESHOLD_AUD = 100_000


def assess_kyc_requirement(customer: dict, total_value_aud: float) -> dict:
    """Given a customer record + transaction value, decide what KYC is needed.

    Returns:
        {
            "required": bool,
            "blocks_sale": bool,
            "tier": "none" | "standard_cdd" | "enhanced_cdd",
            "reason": str,
            "required_documents": list[dict],
        }

    The LLM is never in this decision path. This is deterministic Python.
    """
    ctype = customer.get("customer_type", "business")
    kyc = customer.get("kyc_status", "none")
    ubo = customer.get("ubo_verified", False)
    sanctions = customer.get("sanctions_status", "clear")
    pep = customer.get("pep_status", "clear")

    # Consumer customers — KYC not required (different regulatory regime)
    if ctype == "consumer":
        return {
            "required": False,
            "blocks_sale": False,
            "tier": "none",
            "reason": "Consumer sale — different regulatory regime, no business KYC required.",
            "required_documents": [],
        }

    # Business customer with verified KYC + good risk profile
    if kyc == "verified" and ubo and sanctions == "clear" and pep == "clear":
        # Even verified customers trigger EDD if value exceeds threshold
        if total_value_aud >= EDD_THRESHOLD_AUD:
            return {
                "required": True,
                "blocks_sale": False,  # doesn't block, just flag for monitoring
                "tier": "verified_large_transaction",
                "reason": (
                    f"Verified B2B customer; transaction value (${total_value_aud:,.0f}) "
                    f"exceeds threshold reporting limit (${TTR_FLAG_THRESHOLD_AUD:,.0f}). "
                    f"Flag for ongoing monitoring."
                ),
                "required_documents": [],
            }
        return {
            "required": False,
            "blocks_sale": False,
            "tier": "verified",
            "reason": "Customer KYC verified, UBO confirmed, sanctions/PEP clear.",
            "required_documents": [],
        }

    # KYC missing / pending / expired — required, blocks the sale
    # Tier depends on value + risk indicators
    needs_edd = (
        total_value_aud >= EDD_THRESHOLD_AUD
        or not ubo
        or sanctions != "clear"
        or pep != "clear"
    )
    tier = "enhanced_cdd" if needs_edd else "standard_cdd"

    reasons = []
    if kyc == "none":
        reasons.append("customer not yet KYC-verified")
    elif kyc == "expired":
        reasons.append("KYC verification has expired")
    elif kyc == "pending":
        reasons.append("KYC verification is in progress but not complete")

    if total_value_aud >= EDD_THRESHOLD_AUD:
        reasons.append(f"transaction value (${total_value_aud:,.0f}) ≥ ${EDD_THRESHOLD_AUD:,.0f} threshold")
    if not ubo:
        reasons.append("beneficial ownership not verified")
    if sanctions != "clear":
        reasons.append(f"sanctions screening status: {sanctions}")
    if pep != "clear":
        reasons.append(f"PEP screening status: {pep}")

    return {
        "required": True,
        "blocks_sale": True,
        "tier": tier,
        "reason": (
            f"{'Enhanced' if tier == 'enhanced_cdd' else 'Standard'} CDD required: "
            + "; ".join(reasons) + "."
        ),
        "required_documents": required_documents_for(tier),
    }
