"""
Inbox Agent.

Two-step process, with the LLM doing only the parsing step:

  1. Extract reference numbers (PO/Invoice/Quote/OC) from the current email.
     This is a parsing task the LLM is good at.

  2. Search the corpus deterministically using TWO sources of truth:
     - exact sender email match
     - at least one extracted reference appearing anywhere in subject OR body

If both gates aren't passed, the email is NOT related. Period. Reported as
"no corroborating context" rather than filled with hallucinated narrative.

The agent never decides relevance. The LLM extracts; Python decides.
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Optional

from .. import audit, llm, mock_inbox
from ..schemas import EmailContext, ParsedEmail, RelatedEmail


SYSTEM_INSTRUCTION = """You extract reference numbers from procurement emails.
You return JSON ONLY. You do not invent references that are not present."""


PROMPT_TEMPLATE = """Identify any reference numbers (Purchase Orders, Invoices,
Quotes, Order Confirmations) explicitly present in the email below.

Output JSON:
{{
  "purchase_orders": [<string>],
  "invoices": [<string>],
  "quotes": [<string>],
  "order_confirmations": [<string>]
}}

Rules:
- ONLY include reference numbers that explicitly appear in the email text.
- If no references of a given type are present, return an empty list.
- Preserve the exact form (e.g. "PO00007821", "Q-SFDC-44219", "INV-GH-99821").
- Do NOT invent or infer references.

EMAIL:
---
{email_body}
---
"""


# Backup deterministic regex extractors, used to catch references the LLM missed.
# Pattern: prefix + alphanumeric/dash/underscore tail.
_REGEX_PATTERNS = [
    (re.compile(r"\bPO[-_\s]?[0-9]{4,}\b", re.IGNORECASE), "PO"),
    (re.compile(r"\bP\.?O\.?\s*#?\s*[0-9]{4,}\b", re.IGNORECASE), "PO"),
    (re.compile(r"\bINV[-_]?[A-Z0-9-]{3,}\b", re.IGNORECASE), "INV"),
    (re.compile(r"\bOC[-_][A-Z0-9-]{3,}\b", re.IGNORECASE), "OC"),
    (re.compile(r"\bQ[-_][A-Z0-9-]{3,}\b", re.IGNORECASE), "Q"),
]


def _normalise_ref(ref: str) -> str:
    """Strip whitespace, uppercase, normalise PO punctuation."""
    s = ref.strip().upper()
    # Collapse "P.O. 123" / "PO 123" → "PO00000123"-style? No — keep as-is, just remove spaces and dots
    s = re.sub(r"[.\s]+", "", s)
    return s


def _regex_extract(text: str) -> list[str]:
    """Catch references the LLM may have missed."""
    found = []
    for pattern, _label in _REGEX_PATTERNS:
        for m in pattern.findall(text):
            normalised = _normalise_ref(m)
            if normalised not in found:
                found.append(normalised)
    return found


def gather_context(parsed: ParsedEmail, raw_email_body: str,
                   correlation_id: str, case_id: str) -> EmailContext:
    """Search the corpus for emails that corroborate the email under review.

    Returns an EmailContext with:
      - extracted_references: every reference number we looked for
      - related_emails: corpus matches that satisfy two-sources-of-truth
      - flags: surface-able contradictions (e.g. divergent prices for same item)
      - not_found: references we extracted but found no match for
    """
    audit.log_event(correlation_id, "inbox_agent", "context_search_started",
                    {"sender": parsed.requester.email}, case_id=case_id)

    # Step 1: extract references using the LLM
    try:
        raw = llm.call_json(
            PROMPT_TEMPLATE.format(email_body=raw_email_body),
            system_instruction=SYSTEM_INSTRUCTION,
        )
    except Exception as e:
        audit.log_event(correlation_id, "inbox_agent", "extraction_failed",
                        {"error": str(e)}, case_id=case_id)
        # Fall back to regex-only extraction
        raw = {}

    llm_refs: list[str] = []
    for key in ("purchase_orders", "invoices", "quotes", "order_confirmations"):
        for r in (raw.get(key) or []):
            if r:
                normalised = _normalise_ref(str(r))
                if normalised and normalised not in llm_refs:
                    llm_refs.append(normalised)

    # Step 2: belt-and-braces — deterministic regex sweep too
    regex_refs = _regex_extract(raw_email_body)
    for r in regex_refs:
        if r not in llm_refs:
            llm_refs.append(r)

    # Also pull in any structured refs already on the parsed email
    if parsed.referenced_po:
        normalised = _normalise_ref(parsed.referenced_po)
        if normalised not in llm_refs:
            llm_refs.append(normalised)

    audit.log_event(correlation_id, "inbox_agent", "references_extracted", {
        "count": len(llm_refs), "references": llm_refs,
    }, case_id=case_id)

    if not llm_refs:
        # No references — nothing to corroborate. Honest reporting.
        audit.log_event(correlation_id, "inbox_agent", "context_search_completed",
                        {"matched": 0, "reason": "no_references"}, case_id=case_id)
        return EmailContext(
            extracted_references=[],
            related_emails=[],
            summary="No reference numbers extracted from email; nothing to corroborate.",
            not_found=[],
            flags=[],
        )

    # Step 3: deterministic two-sources-of-truth search
    matches = mock_inbox.find_related(
        sender_email=parsed.requester.email,
        references=llm_refs,
    )

    # Convert to typed model
    related: list[RelatedEmail] = [
        RelatedEmail(
            message_id=m["message_id"],
            from_address=m.get("from", ""),
            to_address=m.get("to", ""),
            subject=m.get("subject", ""),
            body=m.get("body", ""),
            received_at=m.get("received_at", ""),
            doc_type=m.get("doc_type"),
            matched_references=m.get("matched_references", []),
        )
        for m in matches
    ]

    # Compute which references we found vs. didn't
    matched_refs_flat: set[str] = set()
    for m in matches:
        matched_refs_flat.update(m.get("matched_references", []))
    not_found = [r for r in llm_refs if r not in matched_refs_flat]

    # Step 4: surface contradictions as flags (deterministic — no LLM)
    flags = _detect_contradictions(parsed, related)

    # Build a one-line summary for the UI
    if related:
        summary_parts = [f"{len(related)} corroborating email(s) found"]
        if not_found:
            summary_parts.append(f"{len(not_found)} reference(s) unmatched")
        summary = "; ".join(summary_parts) + "."
    else:
        if llm_refs:
            summary = (f"{len(llm_refs)} reference(s) extracted but none "
                       "passed two-sources-of-truth (sender + reference match).")
        else:
            summary = "No reference numbers extracted; no corroborating context."

    audit.log_event(correlation_id, "inbox_agent", "context_search_completed", {
        "matched": len(related), "not_found_count": len(not_found),
        "flag_count": len(flags),
    }, case_id=case_id)

    return EmailContext(
        extracted_references=llm_refs,
        related_emails=related,
        summary=summary,
        not_found=not_found,
        flags=flags,
    )


# ----- Deterministic contradiction detection -----

_PRICE_RE = re.compile(r"\$\s*([0-9][0-9,]*(?:\.[0-9]+)?)")


def _extract_prices(text: str) -> list[Decimal]:
    """Pull out dollar amounts. Best-effort, never raises."""
    out = []
    for m in _PRICE_RE.findall(text):
        try:
            cleaned = m.replace(",", "")
            out.append(Decimal(cleaned))
        except Exception:
            pass
    return out


def _detect_contradictions(parsed: ParsedEmail,
                            related: list[RelatedEmail]) -> list[str]:
    """Look for concrete data contradictions between the email under review
    and the corroborating emails. Deterministic — Python compares numbers,
    LLM doesn't get to narrate."""
    flags: list[str] = []

    if not related:
        return flags

    # Compare total against any matching prior quote totals (rough heuristic:
    # large dollar amounts in the bodies of related emails)
    current_total = parsed.total_amount or Decimal("0")
    if current_total > Decimal("100"):  # only meaningful for non-trivial amounts
        for r in related:
            prior_prices = _extract_prices(r.body)
            # Only consider prices in the same magnitude as the current total
            prior_in_range = [
                p for p in prior_prices
                if Decimal("0.5") < (p / current_total) < Decimal("2")
                and p != current_total
            ]
            for p in prior_in_range:
                # Flag a meaningful difference (>2%)
                pct = abs(current_total - p) / max(current_total, p) * Decimal("100")
                if pct > Decimal("2"):
                    direction = "above" if current_total > p else "below"
                    flags.append(
                        f"Current request total ${current_total:,.0f} is {pct:.0f}% "
                        f"{direction} a prior amount ${p:,.0f} in email "
                        f"'{r.subject[:60]}' ({r.received_at[:10]})."
                    )
                    break  # one per related email is enough

    return flags
