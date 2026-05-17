"""
Email Draft Agent.

Composes draft replies for human review. CANNOT SEND — sending requires
a human click on the email-draft work item. The agent has no SMTP/Graph
client. Containment is architectural, not advisory.
"""
from __future__ import annotations

from .. import audit, llm
from ..schemas import DraftedEmail, ParsedEmail, SAPEnrichment


SYSTEM_INSTRUCTION = """You draft outbound email replies for procurement.
You write professional, concise, factual messages. Never commit to anything
that requires authorisation. Output JSON only."""


PROMPT_TEMPLATE = """Draft an email reply for the situation below.

Output JSON:
{{
  "to": <string, recipient email>,
  "cc": [<string>],
  "subject": <string>,
  "body": <string, the email body — plain text, no markdown>,
  "purpose": <"acknowledge_receipt" | "request_clarification" | "confirm_action" | "decline">
}}

Rules:
- Address the requester by name where known.
- Reference any case ID or PO number if present.
- Be specific about what we're doing or asking.
- Do NOT promise outcomes or commit to amounts/dates unless the situation
  below contains an explicit approved action with that detail.
- Do NOT include legal language or contractual commitments.
- Keep the body under 8 lines.

Situation:
- Purpose: {purpose}
- Original requester: {requester_email} ({requester_name})
- Original summary: {summary}
- Case ID: {case_id}
- Approved action (if any): {approved_action}
- Outstanding question (if any): {outstanding_question}
- Enrichment notes: {enrichment_notes}
"""


def draft_acknowledgement(parsed: ParsedEmail, case_id: str, correlation_id: str) -> DraftedEmail:
    return _draft(
        purpose="acknowledge_receipt",
        parsed=parsed, case_id=case_id, correlation_id=correlation_id,
        approved_action="None — case is under review",
        outstanding_question="None",
        enrichment_notes="None",
    )


def draft_clarification_request(parsed: ParsedEmail, case_id: str,
                                 correlation_id: str, question: str,
                                 enrichment: SAPEnrichment | None = None) -> DraftedEmail:
    notes = enrichment.summary if enrichment else "None"
    return _draft(
        purpose="request_clarification",
        parsed=parsed, case_id=case_id, correlation_id=correlation_id,
        approved_action="None — clarification requested",
        outstanding_question=question,
        enrichment_notes=notes,
    )


def draft_action_confirmation(parsed: ParsedEmail, case_id: str,
                               correlation_id: str, action_summary: str) -> DraftedEmail:
    return _draft(
        purpose="confirm_action",
        parsed=parsed, case_id=case_id, correlation_id=correlation_id,
        approved_action=action_summary,
        outstanding_question="None",
        enrichment_notes="None",
    )


def _draft(purpose: str, parsed: ParsedEmail, case_id: str, correlation_id: str,
           approved_action: str, outstanding_question: str,
           enrichment_notes: str) -> DraftedEmail:
    audit.log_event(correlation_id, "email_draft_agent", "draft_started",
                    {"purpose": purpose}, case_id=case_id)

    raw = llm.call_json(
        PROMPT_TEMPLATE.format(
            purpose=purpose,
            requester_email=parsed.requester.email,
            requester_name=parsed.requester.name,
            summary=parsed.raw_summary,
            case_id=case_id,
            approved_action=approved_action,
            outstanding_question=outstanding_question,
            enrichment_notes=enrichment_notes,
        ),
        system_instruction=SYSTEM_INSTRUCTION,
    )

    drafted = DraftedEmail(
        to=raw.get("to") or parsed.requester.email,
        cc=raw.get("cc") or [],
        subject=raw.get("subject") or f"Re: {parsed.raw_summary[:60]}",
        body=raw.get("body") or "",
        purpose=raw.get("purpose") or purpose,
    )

    audit.log_event(correlation_id, "email_draft_agent", "draft_ready", {
        "purpose": drafted.purpose, "to": drafted.to,
        "subject": drafted.subject, "body_length": len(drafted.body),
    }, case_id=case_id)
    return drafted
