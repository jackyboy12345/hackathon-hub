"""
Reviewer. Produces a human-friendly brief for items that hit the queue.

This is what makes the queue feel premium: the reviewer doesn't just see
"this needs you" — they see "this needs you because X, here's the gist,
and we'd suggest Y."
"""
from __future__ import annotations

from .. import audit, llm
from ..schemas import ParsedEmail, PolicyEvaluation, ReviewBrief


SYSTEM_INSTRUCTION = """You prepare procurement requests for human review.
You write concise, factual briefs. No filler. Output JSON only."""


PROMPT_TEMPLATE = """Produce a brief for a human reviewer.

Output JSON:
{{
  "headline": <one line, max 80 chars, what is being requested and why it's flagged>,
  "key_facts": [<string>, ...],
  "concerns": [<string>, ...],
  "suggested_action": "approve" | "approve_with_changes" | "reject" | "request_more_info",
  "suggested_action_reason": <one sentence>
}}

Rules:
- key_facts: 3-5 bullets, the things a reviewer needs at a glance.
- concerns: plain-English explanation of what tripped the rules.
- suggested_action: your recommendation. Be conservative; if in doubt, request more info.
- Total length: brief, scannable. No prose paragraphs.

Parsed request:
{parsed_json}

Policy evaluation:
{policy_json}
"""


def prepare_brief(
    parsed: ParsedEmail,
    evaluation: PolicyEvaluation,
    correlation_id: str,
    case_id: str | None = None,
) -> ReviewBrief:
    audit.log_event(correlation_id, "reviewer", "brief_started", case_id=case_id)

    raw = llm.call_json(
        PROMPT_TEMPLATE.format(
            parsed_json=parsed.model_dump_json(indent=2),
            policy_json=evaluation.model_dump_json(indent=2),
        ),
        system_instruction=SYSTEM_INSTRUCTION,
    )

    brief = ReviewBrief(
        headline=raw.get("headline", parsed.raw_summary)[:120],
        key_facts=raw.get("key_facts", [])[:6],
        concerns=raw.get("concerns", [])[:6],
        suggested_action=raw.get("suggested_action", "request_more_info"),
        suggested_action_reason=raw.get("suggested_action_reason", ""),
    )

    audit.log_event(correlation_id, "reviewer", "brief_ready", {
        "headline": brief.headline,
        "suggested_action": brief.suggested_action,
    }, case_id=case_id)

    return brief
