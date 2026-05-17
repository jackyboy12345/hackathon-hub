"""
Data contracts for the Approval Hub.

v2 adds:
- Case: a stateful container for one email's lifecycle
- WorkItem: a unit of work in one of three queues (sap / human / email_draft)
- SAPEnrichment: typed evidence the SAP agent gathers
- DraftedEmail: a draft reply awaiting review
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, ConfigDict


# ---------- Email Agent output ----------

class Requester(BaseModel):
    name: str
    email: str
    department: Optional[str] = None
    inferred_role: Optional[Literal["ic", "manager", "exec"]] = None


class LineItem(BaseModel):
    description: str
    category: Literal["hardware", "software_license", "services", "other"]
    quantity: int = 1
    unit_price: Decimal = Decimal("0")
    line_total: Decimal = Decimal("0")
    vendor_name: Optional[str] = None
    vendor_id: Optional[str] = None
    material_id: Optional[str] = None  # v2.15 — explicit SAP code when parser found one
    back_order: bool = False           # v2.15 — flagged by SAP enrichment when stock=0
    promised_date: Optional[str] = None  # v2.15 — per-line dispatch when different from header


class ParsedEmail(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    email_id: str
    intent: Literal[
        "procurement_request", "status_check", "amendment",
        "po_delay", "price_update", "other",
        # v2.15 — sales-side intents
        "sales_order", "b2b_order", "retail_consumer_order",
        "customer_enquiry", "supplier_amendment",
    ]
    confidence: float = Field(ge=0, le=1)
    requester: Requester
    items: list[LineItem] = Field(default_factory=list)
    total_amount: Decimal = Decimal("0")
    currency: str = "USD"
    urgency: Literal["low", "normal", "high", "critical"] = "normal"
    justification: Optional[str] = None
    cost_center: Optional[str] = None
    needed_by: Optional[date] = None
    raw_summary: str
    parser_notes: Optional[str] = None
    # v2 fields for new intents
    referenced_po: Optional[str] = None
    referenced_material: Optional[str] = None
    proposed_new_date: Optional[date] = None
    proposed_new_price: Optional[Decimal] = None
    # v2.15 — sales-side fields
    customer_id: Optional[str] = None
    customer_name: Optional[str] = None
    customer_email: Optional[str] = None
    customer_po_reference: Optional[str] = None
    proposed_new_lead_time_days: Optional[int] = None
    # v2.19 — when customer references a specific quote (MOQ, special deal),
    # we honour the quoted price instead of aligning to published rates.
    quote_reference: Optional[str] = None


# ---------- Policy Engine ----------

class RuleMatch(BaseModel):
    rule_id: str
    name: str
    severity: Literal["info", "warn", "block"]
    message: str
    source: Literal["deterministic", "llm_judgment", "sap_enrichment", "email_context"] = "deterministic"


class SuggestedAction(BaseModel):
    action: Literal["approve", "approve_with_changes", "reject", "request_more_info"]
    reason: str


class PolicyEvaluation(BaseModel):
    decision: Literal["auto_approve", "human_review", "reject", "needs_enrichment"]
    matched_rules: list[RuleMatch] = Field(default_factory=list)
    violations: list[RuleMatch] = Field(default_factory=list)
    suggested_action: Optional[SuggestedAction] = None
    confidence: float = Field(ge=0, le=1, default=1.0)
    reasoning: str = ""
    requires_human: bool = False
    enrichment_requests: list[str] = Field(default_factory=list)


# ---------- SAP enrichment evidence ----------

class SAPMaterialInfo(BaseModel):
    material_id: str
    description: str
    category: str
    current_year_price: Optional[Decimal] = None
    next_year_price: Optional[Decimal] = None
    contract_vendor: Optional[str] = None
    notes: Optional[str] = None


class SAPPurchaseOrderInfo(BaseModel):
    po_id: str
    vendor_id: str
    vendor_name: str
    status: str
    line_items: list[dict] = Field(default_factory=list)
    total_value: Decimal = Decimal("0")
    currency: str = "USD"


class SAPVendorInfo(BaseModel):
    vendor_id: str
    name: str
    approved: bool
    on_time_rate: Optional[float] = None
    notes: Optional[str] = None


class SAPEnrichment(BaseModel):
    materials: list[SAPMaterialInfo] = Field(default_factory=list)
    purchase_orders: list[SAPPurchaseOrderInfo] = Field(default_factory=list)
    vendors: list[SAPVendorInfo] = Field(default_factory=list)
    summary: str = ""
    flags: list[str] = Field(default_factory=list)
    not_found: list[str] = Field(default_factory=list)


# ---------- SAP write actions ----------

class SAPLineItem(BaseModel):
    material_text: str
    quantity: int
    unit: str = "EA"
    net_price: Decimal
    currency: str
    vendor_id: Optional[str] = None
    delivery_date: date


class SAPCreatePR(BaseModel):
    document_type: str = "NB"
    requester_id: str
    cost_center: Optional[str] = None
    items: list[SAPLineItem]
    header_note: str


class SAPUpdateDeliveryDate(BaseModel):
    po_id: str
    line_no: int
    new_date: date
    reason: str


class SAPUpdateMaterialPrice(BaseModel):
    material_id: str
    condition_type: str
    new_price: Decimal
    currency: str
    valid_from: date
    valid_to: Optional[date] = None
    reason: str


class SAPResult(BaseModel):
    success: bool
    sap_document_id: Optional[str] = None
    status: Optional[str] = None
    message: str = ""
    raw_response: dict = Field(default_factory=dict)


# ---------- Reviewer brief ----------

class ReviewBrief(BaseModel):
    headline: str
    key_facts: list[str]
    concerns: list[str]
    suggested_action: Literal["approve", "approve_with_changes", "reject", "request_more_info"]
    suggested_action_reason: str


# ---------- Email inbox context (new in v2.2) ----------

class RelatedEmail(BaseModel):
    """One email from the corpus that matched the two-sources-of-truth filter."""
    message_id: str
    from_address: str  # field name 'from' is reserved
    to_address: str
    subject: str
    body: str
    received_at: str
    doc_type: Optional[str] = None
    matched_references: list[str] = Field(default_factory=list)


class EmailContext(BaseModel):
    """Evidence the inbox agent has gathered about a case from the email corpus.

    The inbox agent uses TWO sources of truth (sender match + reference number
    match). If either is missing, no result is included — no hallucinated
    relationships."""
    extracted_references: list[str] = Field(default_factory=list)  # what we looked for
    related_emails: list[RelatedEmail] = Field(default_factory=list)  # what we found
    summary: str = ""
    not_found: list[str] = Field(default_factory=list)  # references with no match
    flags: list[str] = Field(default_factory=list)  # contradictions worth surfacing


# ---------- Drafted email ----------

class DraftedEmail(BaseModel):
    to: str
    cc: list[str] = Field(default_factory=list)
    subject: str
    body: str
    purpose: str


# ---------- Work items ----------

WorkItemQueue = Literal["sap", "human", "email_draft", "compliance", "purchase"]
WorkItemStatus = Literal["pending", "in_progress", "completed", "failed", "cancelled"]


class WorkItem(BaseModel):
    item_id: str
    case_id: str
    queue: WorkItemQueue
    kind: str
    status: WorkItemStatus = "pending"
    created_at: datetime
    updated_at: datetime
    payload: dict = Field(default_factory=dict)
    result: dict = Field(default_factory=dict)
    note: Optional[str] = None


# ---------- Case ----------

CaseStatus = Literal["open", "enriching", "awaiting_human", "drafting", "executing", "closed"]


class Case(BaseModel):
    case_id: str
    correlation_id: str
    created_at: datetime
    updated_at: datetime
    status: CaseStatus = "open"
    parsed_email: ParsedEmail
    raw_email_body: str
    policy_evaluations: list[PolicyEvaluation] = Field(default_factory=list)
    enrichment: SAPEnrichment = Field(default_factory=SAPEnrichment)
    email_context: EmailContext = Field(default_factory=EmailContext)
    final_outcome: Optional[str] = None
    # v2.17 — for sales-side cases, the SO is auto-created in SAP before human review
    auto_created_so_id: Optional[str] = None


# ---------- Audit ----------

class AuditEntry(BaseModel):
    entry_id: str
    sequence: int
    timestamp: datetime
    correlation_id: str
    case_id: Optional[str] = None
    component: str
    event: str
    detail: dict = Field(default_factory=dict)
    content_hash: Optional[str] = None


# ---------- Hub orchestration result ----------

class HubResult(BaseModel):
    correlation_id: str
    case_id: str
    parsed_email: ParsedEmail
    policy_evaluation: PolicyEvaluation
    enrichment: SAPEnrichment = Field(default_factory=SAPEnrichment)
    email_context: EmailContext = Field(default_factory=EmailContext)
    work_items: list[WorkItem] = Field(default_factory=list)
    case_status: CaseStatus = "open"
    summary: str = ""
