"""
Deterministic policy engine.

v2: same YAML evaluator as v1, plus a post-enrichment pass that turns SAP
enrichment flags (price mismatches, vendor on-time issues, PO delay deltas)
into RuleMatches with source="sap_enrichment".

This lets the policy reasoning surface concrete data points like
"Email price $400 is above $200 contract price for 2026" instead of just
"price update needs review."
"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from ..schemas import EmailContext, ParsedEmail, PolicyEvaluation, RuleMatch, SAPEnrichment


POLICY_PATH = Path(__file__).resolve().parent.parent.parent / "policies" / "procurement.yaml"


# ---------- Path resolution ----------

def _resolve_path(obj: Any, path: str) -> list[Any]:
    parts = path.split(".")
    current: list[Any] = [obj]
    for part in parts:
        if part in ("any", "all"):
            continue
        next_values: list[Any] = []
        for value in current:
            if value is None:
                next_values.append(None)
                continue
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        next_values.append(item.get(part))
                    else:
                        next_values.append(getattr(item, part, None))
            elif isinstance(value, dict):
                next_values.append(value.get(part))
            else:
                next_values.append(getattr(value, part, None))
        current = next_values
    return current


def _path_quantifier(path: str) -> str:
    parts = path.split(".")
    if "any" in parts:
        return "any"
    if "all" in parts:
        return "all"
    return "single"


# ---------- Operators ----------

def _to_decimal(v: Any) -> Decimal:
    if v is None:
        return Decimal("0")
    if isinstance(v, Decimal):
        return v
    return Decimal(str(v))


OPERATORS = {
    "eq": lambda a, b: a == b,
    "gt": lambda a, b: a is not None and _to_decimal(a) > _to_decimal(b),
    "gte": lambda a, b: a is not None and _to_decimal(a) >= _to_decimal(b),
    "lt": lambda a, b: a is not None and _to_decimal(a) < _to_decimal(b),
    "lte": lambda a, b: a is not None and _to_decimal(a) <= _to_decimal(b),
    "in": lambda a, b: a in b,
    "not_null": lambda a, b: (a is not None) if b else (a is None),
    "is_null": lambda a, b: (a is None) if b else (a is not None),
    "contains": lambda a, b: a is not None and b in str(a),
}


def _check_condition(value: Any, condition: dict) -> bool:
    for op, expected in condition.items():
        fn = OPERATORS.get(op)
        if not fn:
            raise ValueError(f"Unknown operator: {op}")
        if not fn(value, expected):
            return False
    return True


def _check_path(parsed: ParsedEmail, path: str, condition: dict) -> bool:
    quantifier = _path_quantifier(path)
    values = _resolve_path(parsed.model_dump(), path)
    if quantifier == "any":
        return any(_check_condition(v, condition) for v in values)
    if quantifier == "all":
        return len(values) > 0 and all(_check_condition(v, condition) for v in values)
    return all(_check_condition(v, condition) for v in values)


def _evaluate_rule(parsed: ParsedEmail, rule: dict) -> RuleMatch | None:
    conditions = rule.get("when", {})
    for path, condition in conditions.items():
        if not _check_path(parsed, path, condition):
            return None
    then = rule.get("then", {})
    return RuleMatch(
        rule_id=rule["id"],
        name=rule.get("name", rule["id"]),
        severity=then.get("severity", "info"),
        message=then.get("message", ""),
        source="deterministic",
    )


def load_policy(path: Path | None = None) -> list[dict]:
    p = path or POLICY_PATH
    with open(p, "r") as f:
        data = yaml.safe_load(f)
    return data.get("rules", [])


def evaluate(parsed: ParsedEmail, rules: list[dict] | None = None,
             enrichment: SAPEnrichment | None = None,
             email_context: EmailContext | None = None) -> PolicyEvaluation:
    if rules is None:
        rules = load_policy()

    matched: list[RuleMatch] = []
    rule_decisions: list[tuple[str, str]] = []

    for rule in rules:
        match = _evaluate_rule(parsed, rule)
        if match:
            matched.append(match)
            rule_decisions.append(
                (rule["id"], rule.get("then", {}).get("decision", "auto_approve"))
            )

    # Post-enrichment: turn SAP flags into rule matches
    if enrichment:
        for i, flag in enumerate(enrichment.flags):
            severity = "warn"
            if "exceeds" in flag.lower() or "tolerance" in flag.lower() and "exceed" in flag.lower():
                severity = "warn"
            matched.append(RuleMatch(
                rule_id=f"sap.flag.{i}",
                name="SAP enrichment finding",
                severity=severity,
                message=flag,
                source="sap_enrichment",
            ))
            rule_decisions.append((f"sap.flag.{i}", "human_review"))

        for i, missing in enumerate(enrichment.not_found):
            matched.append(RuleMatch(
                rule_id=f"sap.notfound.{i}",
                name="SAP data not found",
                severity="info",
                message=missing,
                source="sap_enrichment",
            ))

    # Post-context: surface inbox-corroboration findings
    if email_context:
        for i, flag in enumerate(email_context.flags):
            matched.append(RuleMatch(
                rule_id=f"inbox.flag.{i}",
                name="Inbox corroboration finding",
                severity="warn",
                message=flag,
                source="email_context",
            ))
            rule_decisions.append((f"inbox.flag.{i}", "human_review"))

        # Unmatched references — informational, doesn't escalate
        for i, missing in enumerate(email_context.not_found):
            matched.append(RuleMatch(
                rule_id=f"inbox.notfound.{i}",
                name="Reference unmatched",
                severity="info",
                message=f"Reference {missing} extracted but not found in corpus from {parsed.requester.email}",
                source="email_context",
            ))

    decisions = {d for _, d in rule_decisions}

    # v2.15 — sales-side overlay rules. Apply after generic rules but before
    # final decision so deterministic Python wins where it matters.
    if parsed.intent in ("sales_order", "b2b_order", "retail_consumer_order"):
        # Architectural principle: SAP writes (incl. SO creation) ALWAYS require
        # a human click. Even auto-approved-on-pricing retail orders still get
        # spawned as pending; reviewer clicks Approve to fire the SO write.
        matched.append(RuleMatch(
            rule_id="sales.so.requires_human",
            name="Sales order — human must create SO",
            severity="info",
            message="Sales order will be created in SAP only on reviewer approval.",
            source="deterministic",
        ))
        rule_decisions.append(("sales.so.requires_human", "human_review"))
        decisions = {d for _, d in rule_decisions}

        # Rule: B2B orders >= $10k always require human review (sign-off threshold)
        try:
            total = float(parsed.total_amount or 0)
        except (TypeError, ValueError):
            total = 0
        if parsed.intent in ("sales_order", "b2b_order") and total >= 10000:
            matched.append(RuleMatch(
                rule_id="sales.threshold.10k",
                name="Sales sign-off threshold",
                severity="info",
                message=f"Order value ${total:,.0f} ≥ $10,000 — requires human approval.",
                source="deterministic",
            ))
            rule_decisions.append(("sales.threshold.10k", "human_review"))
            decisions = {d for _, d in rule_decisions}

        # v2.19 — Per-line pricing check. Online orders inherit OUR portal pricing
        # by definition (customer used our website). If the parsed price differs:
        #   - WITH quote_reference: honour the customer's quoted price (MOQ/special deal)
        #   - WITHOUT quote_reference: silently align to OUR standard pricing, note in email
        # Either way this is INFO, never BLOCK. Customer placed via our portal → no fraud signal.
        has_quote_ref = bool(getattr(parsed, "quote_reference", None))
        if enrichment and enrichment.materials:
            mat_by_id = {m.material_id: m for m in enrichment.materials}
            mat_by_desc = {m.description.lower(): m for m in enrichment.materials if m.description}
            for idx, item in enumerate(parsed.items):
                m = None
                if getattr(item, "material_id", None):
                    m = mat_by_id.get(item.material_id)
                if not m and item.description:
                    m = mat_by_desc.get(item.description.lower())
                if not m or m.current_year_price is None:
                    continue
                contract = float(m.current_year_price)
                quoted = float(item.unit_price or 0)
                if contract <= 0 or quoted <= 0:
                    continue
                diff_pct = abs(quoted - contract) / contract * 100
                if diff_pct >= 1.0:  # any meaningful difference
                    if has_quote_ref:
                        msg = (f"Line {idx+1} ({item.description[:30]}): customer-quoted "
                               f"${quoted:.2f} vs published ${contract:.2f}. "
                               f"Quote reference '{parsed.quote_reference}' on file — honouring quoted price.")
                    else:
                        msg = (f"Line {idx+1} ({item.description[:30]}): order shows "
                               f"${quoted:.2f}, published price is ${contract:.2f}. "
                               f"Aligning SO to our published pricing.")
                    matched.append(RuleMatch(
                        rule_id=f"sales.price.note.{idx}",
                        name="Pricing alignment",
                        severity="info",
                        message=msg,
                        source="deterministic",
                    ))

    # Customer enquiry → always human review (no commitment, but reviewer must respond)
    if parsed.intent == "customer_enquiry":
        matched.append(RuleMatch(
            rule_id="sales.enquiry.routing",
            name="Customer enquiry",
            severity="info",
            message="Customer requested information — needs human-drafted response.",
            source="deterministic",
        ))
        rule_decisions.append(("sales.enquiry.routing", "human_review"))
        decisions = {d for _, d in rule_decisions}

    # Supplier amendment → always human (price + lead-time changes)
    if parsed.intent == "supplier_amendment":
        matched.append(RuleMatch(
            rule_id="procurement.supplier_amendment.routing",
            name="Supplier amendment (price + lead time)",
            severity="warn",
            message="Supplier proposed price and lead-time changes — review and approve.",
            source="deterministic",
        ))
        rule_decisions.append(("procurement.supplier_amendment.routing", "human_review"))
        decisions = {d for _, d in rule_decisions}

    if "reject" in decisions:
        decision = "reject"
    elif "human_review" in decisions:
        decision = "human_review"
    elif "auto_approve" in decisions:
        decision = "auto_approve"
    else:
        decision = "human_review"

    violations = [m for m in matched if m.severity in ("warn", "block")]

    if not matched:
        reasoning = "No rules matched. Defaulting to human review."
    elif decision == "auto_approve":
        reasoning = "All checks passed; safe to auto-approve."
    elif decision == "human_review":
        reasoning = f"{len(violations)} rule(s) flagged this for human review."
    else:
        reasoning = "Request was rejected by policy."

    return PolicyEvaluation(
        decision=decision,
        matched_rules=matched,
        violations=violations,
        reasoning=reasoning,
        requires_human=(decision == "human_review"),
        confidence=1.0 if matched else 0.5,
    )
