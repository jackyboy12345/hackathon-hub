"""
Mock inbox corpus.

Seeded with realistic procurement email history — quotes, invoices, POs, order
confirmations, plus unrelated noise. New emails processed through the hub get
appended to this corpus, so context builds up across a demo session.

The inbox agent searches this corpus using TWO-SOURCES-OF-TRUTH:
  1. exact sender match (case-insensitive)
  2. reference number match anywhere in subject OR body

If both don't hit, the email is NOT considered related. No partial matches.
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional


# ----- Seeded corpus -----
# Each email: message_id, from, to, subject, body, received_at, doc_type (hint only)
SEED_EMAILS: list[dict] = [
    # ============ Stellar Electronics capacitor thread ============
    # (Sets up the inbox-corroboration money shot: a future $84k quote
    # referencing Q-CAP-44219 will be corroborated against this prior
    # $79.2k quote with the same reference number.)
    {
        "message_id": "MSG-2026-04-12-01",
        "from": "accounts@stellarelectronics.com.au",
        "to": "procurement@acme.com",
        "subject": "Capacitor batch Q3 quote — Q-CAP-44219",
        "body": """Hi procurement team,

As discussed, please find our quote for the Q3 capacitor batch.

Quote: Q-CAP-44219
Item: Motor-start capacitor 50uF, industrial grade — 2000 units
Pricing: $79,200 AUD for the batch (volume discount applied)
Quote valid until: 2026-06-30

Let me know if you'd like to proceed.

Best regards,
Pat Williams
Stellar Electronics Account Executive""",
        "received_at": "2026-04-12T14:30:00",
        "doc_type": "quote",
    },
    {
        "message_id": "MSG-2026-04-13-01",
        "from": "procurement@acme.com",
        "to": "accounts@stellarelectronics.com.au",
        "subject": "Re: Capacitor batch Q3 quote — Q-CAP-44219",
        "body": """Hi Pat,

Thanks for the quote Q-CAP-44219. We're reviewing internally and will get back to you next week.

Could you confirm whether the $79,200 includes the moisture-resistant variants or just the standard industrial grade?

Thanks,
Procurement""",
        "received_at": "2026-04-13T09:15:00",
        "doc_type": "quote_reply",
    },
    {
        "message_id": "MSG-2026-04-14-01",
        "from": "accounts@stellarelectronics.com.au",
        "to": "procurement@acme.com",
        "subject": "Re: Capacitor batch Q3 quote — Q-CAP-44219",
        "body": """Hi,

Confirming Q-CAP-44219 is for the standard industrial grade only — moisture-resistant variants are quoted separately.

Best,
Pat""",
        "received_at": "2026-04-14T11:00:00",
        "doc_type": "quote_reply",
    },

    # ============ Kingfisher Bearings PO + delivery chain ============
    {
        "message_id": "MSG-2026-03-20-01",
        "from": "accounts@kingfisherbearings.com.au",
        "to": "procurement@acme.com",
        "subject": "Order confirmation OC-KFB-77821 / your PO00007910",
        "body": """Hi,

Confirming receipt of your purchase order PO00007910.

Order confirmation: OC-KFB-77821
Items: 480 x Ball Bearing 25mm at $7.42 AUD each
Total: $3,561.60 AUD
Delivery date: 2026-05-20
Ship-to: ACME Manufacturing Plant 2000

Thanks for your business.

Kingfisher Bearings Operations""",
        "received_at": "2026-03-20T16:45:00",
        "doc_type": "order_confirmation",
    },
    {
        "message_id": "MSG-2026-04-25-01",
        "from": "deliveries@kingfisherbearings.com.au",
        "to": "procurement@acme.com",
        "subject": "Shipment update for PO00007910",
        "body": """Hi,

Heads up — shipment for PO00007910 (OC-KFB-77821) is on track for the 2026-05-20 delivery date. Tracking number to follow next week.

Best,
Kingfisher Bearings Logistics""",
        "received_at": "2026-04-25T10:00:00",
        "doc_type": "delivery_update",
    },

    # ============ Premium Motor Co. PO + delay history ============
    {
        "message_id": "MSG-2026-02-10-01",
        "from": "accounts@premiummotor.com.au",
        "to": "procurement@acme.com",
        "subject": "Quote Q-PMC-2026-0118 for motor unit bundle",
        "body": """Hi,

Quote Q-PMC-2026-0118:
- 4 x AC Motor Unit 3000W — $799 ea
- 4 x DC Motor Unit 1500W — $542 ea
- 4 x EC Motor Drive Controller — $325 ea
- 4 x Motor Mounting Bracket Heavy — $52 ea
Total: $6,872 AUD

Delivery: 2026-04-15 from order date.

Premium Motor Co. Sales""",
        "received_at": "2026-02-10T13:00:00",
        "doc_type": "quote",
    },
    {
        "message_id": "MSG-2026-02-15-01",
        "from": "accounts@premiummotor.com.au",
        "to": "procurement@acme.com",
        "subject": "Order confirmation for PO00007821",
        "body": """Confirming PO00007821 against quote Q-PMC-2026-0118.

Order confirmation: OC-PMC-55401
Total: $6,872 AUD
Delivery: 2026-04-15
Reference your purchase order: PO00007821

Premium Motor Co.""",
        "received_at": "2026-02-15T09:30:00",
        "doc_type": "order_confirmation",
    },
    {
        "message_id": "MSG-2026-03-22-01",
        "from": "ops@premiummotor.com.au",
        "to": "procurement@acme.com",
        "subject": "Minor delay update — PO00007821",
        "body": """Hi,

Small heads-up on PO00007821 — we're still tracking to 2026-04-15 but coil-winding components are tight. We'll update if anything shifts.

Premium Motor Co. Operations""",
        "received_at": "2026-03-22T15:00:00",
        "doc_type": "delivery_update",
    },

    # ============ AeroMotor Industries 2026 corporate-pricing quote ============
    {
        "message_id": "MSG-2026-01-30-01",
        "from": "b2b@aeromotor.com.au",
        "to": "procurement@acme.com",
        "subject": "2026 corporate pricing — Quote Q-AMI-2026-0044",
        "body": """Dear procurement,

2026 corporate pricing summary, valid Q1-Q2:

Quote Q-AMI-2026-0044
- AC Motor Unit 3000W — $799 AUD ea
- AC Motor Unit 5000W — $1,180 AUD ea
- EC Motor Drive Controller — $325 AUD ea

Volume discount available above 25 units.

Best,
AeroMotor Industries B2B""",
        "received_at": "2026-01-30T12:00:00",
        "doc_type": "quote",
    },

    # ============ A historical invoice (for cross-checking) ============
    {
        "message_id": "MSG-2026-03-05-01",
        "from": "accounts@alliedsheetmetal.com.au",
        "to": "procurement@acme.com",
        "subject": "Invoice INV-ASM-99821 — Industrial Frame batch renewal",
        "body": """Allied Sheet Metal Invoice INV-ASM-99821

100 x Industrial Frame 1800mm — bulk fabrication run
Unit price: $547 AUD
Total: $54,700 AUD

Payment terms: Net 30
Reference: PO00006544 (renewal)""",
        "received_at": "2026-03-05T08:00:00",
        "doc_type": "invoice",
    },

    # ============ Noise — unrelated emails to test that the filter actually filters ============
    {
        "message_id": "MSG-2026-04-01-99",
        "from": "newsletter@hvacindustry.com.au",
        "to": "procurement@acme.com",
        "subject": "April HVAC industry highlights",
        "body": "Top ventilation industry trends this month...",
        "received_at": "2026-04-01T07:00:00",
        "doc_type": "newsletter",
    },
    {
        "message_id": "MSG-2026-04-22-99",
        "from": "events@ausfan.com.au",
        "to": "procurement@acme.com",
        "subject": "You're invited — Q3 AusFan Manufacturing Summit",
        "body": "Save the date for our Q3 event...",
        "received_at": "2026-04-22T10:00:00",
        "doc_type": "marketing",
    },
    {
        "message_id": "MSG-2026-04-08-99",
        "from": "hr@acme.com",
        "to": "procurement@acme.com",
        "subject": "Q3 office supply budget review",
        "body": "Internal note — no PO references here, just a budget memo.",
        "received_at": "2026-04-08T09:00:00",
        "doc_type": "internal",
    },

    # ============ A divergent prior Stellar Electronics quote at $79,200 — money-shot setup ============
    # (Same vendor + same item but a different quote number, set up to contradict
    # a future $84k request claiming to be for the same engagement.)
    {
        "message_id": "MSG-2026-03-15-01",
        "from": "accounts@stellarelectronics.com.au",
        "to": "procurement@acme.com",
        "subject": "Earlier capacitor batch quote — Q-CAP-43011",
        "body": """Hi procurement,

Earlier quote for reference — Q-CAP-43011.

Motor-start capacitor 50uF, industrial grade — 2000 units
$79,200 AUD for the batch (Q1 pricing, this quote expired 2026-04-30)

This was superseded by Q-CAP-44219 sent 2026-04-12.

Pat""",
        "received_at": "2026-03-15T11:00:00",
        "doc_type": "quote",
    },
]


# ----- In-memory corpus (extended at runtime as new emails are processed) -----
_CORPUS: list[dict] = list(SEED_EMAILS)


def all_emails() -> list[dict]:
    """All emails in the corpus, newest first."""
    return sorted(_CORPUS, key=lambda e: e.get("received_at", ""), reverse=True)


def add_email(email: dict) -> None:
    """Append a processed email to the corpus so future searches can find it."""
    _CORPUS.append(email)


def reset_corpus() -> None:
    """Reset back to the seeded state (used by /api/reset)."""
    global _CORPUS
    _CORPUS = list(SEED_EMAILS)


# ----- Two-sources-of-truth filter (deterministic, no LLM) -----

def find_related(
    sender_email: str,
    references: list[str],
    exclude_message_id: Optional[str] = None,
) -> list[dict]:
    """Return emails that satisfy BOTH:
      1. Exact sender email match (case-insensitive)
      2. At least one of the given references appears anywhere in subject OR body

    references: list of cleaned reference strings (PO numbers, invoice numbers,
                quote numbers, order confirmation numbers).
    """
    if not sender_email or not references:
        return []

    sender_lc = sender_email.strip().lower()
    refs_upper = [r.strip().upper() for r in references if r and r.strip()]
    if not refs_upper:
        return []

    matches: list[dict] = []
    for email in _CORPUS:
        if exclude_message_id and email.get("message_id") == exclude_message_id:
            continue

        # Sender match — exact, case-insensitive
        if (email.get("from") or "").strip().lower() != sender_lc:
            continue

        # Reference match — any ref in subject or body
        haystack = (
            (email.get("subject", "") + " " + email.get("body", "")).upper()
        )
        matched_refs = [r for r in refs_upper if r in haystack]
        if not matched_refs:
            continue

        # Both gates passed
        matches.append({**email, "matched_references": matched_refs})

    # Newest first
    return sorted(matches, key=lambda e: e.get("received_at", ""), reverse=True)
