# Build Window Plan — May 11–19

Single document for the hackathon build window. Pick this up on May 11 with fresh eyes; don't burn time re-deriving what's already decided here.

---

## Where we are at end of pre-build session (May 9)

**Shipped: v2.6.**
- Hub on port 8000, standalone SAP service on port 8001, HTTP boundary with shared-secret auth
- 367 fan-business materials, 25 vendors, 30 customers, 100 BOMs, 400 POs, 500 SOs, 813 stock rows
- Three agents: email, SAP, inbox (two-sources-of-truth corroboration)
- Three queues: Human, SAP write, Email Draft
- Hub UI: editorial cream/serif aesthetic
- SAP UI: faux-SAP grey/blue, login screen, Easy Access, 5 transactions (MD04 / VL06G / VA03 / ME2N60 / MB420), CSV export, no row cap
- Chat with SAP on human review pages (one-shot, bounded query catalogue, audit-logged)
- Pre-approval reports on SAP queue items
- Graceful degradation when SAP is unreachable
- Full audit chain across all surfaces

**User feedback at end of session:** *"Functionally everything looks good. UI is clean, it passes."* The product is at a defensible demo state right now.

**Architectural property:** the LLM is parser/planner; Python is judge. The hub is a compliance recogniser and gate, not a compliance doer. Fail-to-human is a feature.

---

## Build window priorities (in order)

Order is set. Don't reshuffle on the fly during build week.

1. **v2.7 — Hub-side analytical reports** (~5 hours). Three reports: vendor scorecard, slow-moving stock, open commitment summary.
2. **v2.7.1 — Inbox redesign + fan-business sample emails** (~2 hours). Polish the inbox UI to feel like an email client; replace IT/software samples with fan-business ones.
3. **v2.8 — KYC compliance layer** (~6 hours). One additional compliance domain that demonstrates the hub generalises beyond procurement writes. Now spec'd against Australian AML/KYC regulatory framework — see "v2.8 expanded" below.
4. **Submission materials** (long description, slides, video) — May 14 onwards.
5. **Deploy** decision — Day 1 of build window. Either deploy hub + SAP somewhere public, or document local-run-only and accept that risk.

---

## v2.7 — Hub-side analytical reports

### Architectural property to preserve

Same as everywhere else in the hub: **LLM picks; Python executes; LLM never sees the result and decides what's important.**

Wrong version: *"Agent, summarise vendor performance for me."* — LLM in the analytical loop, can't audit reasoning.

Right version: *"Agent, fetch vendors. Fetch POs. Fetch deliveries. Hand the data to the report engine. Report engine joins, computes, ranks deterministically. Output is reproducible."*

If a report run produces different output on two consecutive executions over the same data, something's wrong. Reports are deterministic by design.

### Data flow

```
1. User clicks "Run report" on hub /reports page
2. Hub orchestrator triggers SAP agent with the report kind
3. SAP agent fetches required raw data via the bounded query catalogue
   (multiple queries: vendors + POs + deliveries, etc.)
4. Agent returns raw data to the hub
5. Hub's report engine (pure Python) joins / computes / ranks / formats
6. Hub renders the result in the UI + offers CSV export
7. Audit log captures: report kind, raw queries run, output document ID
```

### The three reports

#### Report 1 — Vendor scorecard

**Purpose:** rank vendors by reliability and commitment exposure. Highlight underperformers.

**Inputs:** all vendors, all open POs (still_to_deliver_qty > 0), all deliveries.

**Computed columns (per vendor):**
- Vendor ID, Name
- On-time rate (already on the vendor record)
- Open POs count
- Total open commitment value (`sum(still_to_deliver_qty * net_price)`)
- Avg PO value
- Risk flag (`on_time_rate < 0.85 AND open_commitment > $50k` → high-risk)

**Sort:** by total open commitment, descending. Risk flags surface at the top.

**Demo moment:** V00309 Premium Motor Co. (74% on-time) and V00210 TechCorp (78%) both light up as risk flags with significant open commitments. Procurement manager looking at this for the first time would say *"why are we letting these two handle our motors?"*

#### Report 2 — Slow-moving stock

**Purpose:** find materials with stock on hand but no recent sales velocity. Inventory write-down candidates.

**Inputs:** all stock rows, sales orders from last 90 days.

**Computed columns (per material):**
- Material ID, Description, Type, Group
- Total stock on hand (across all plants)
- Stock value (qty × std_cost)
- Sales orders in last 90 days (count, total qty)
- Days since last sale (or "no sales in 90 days")
- Slow-moving flag (`stock_value > $1000 AND no sales in 90 days`)

**Sort:** by stock value descending, slow-moving flagged first.

**Demo moment:** specific FERT items with deep stock and no sales surface as write-down candidates. *"This is $23k of inventory the business should consider clearing."*

#### Report 3 — Open commitment summary

**Purpose:** total $ value of all open POs, sliced by vendor and by material group. Cash flow planning.

**Inputs:** all POs where `still_to_deliver_qty > 0`.

**Two views in the same report:**
- **By vendor:** vendor ID, name, open PO count, total commitment, avg delivery date
- **By material group:** group code, group name, open PO count, total commitment

**Demo moment:** *"Across 132 open POs, we have $X open commitment. The Premium Motor Co. line alone represents $Y. The next delivery date for that vendor is Z."*

### Build sequence

Aim for one full report end-to-end before starting the next.

1. **Data model + agent capability** (45 min)
   - Add a "bulk fetch" function to the SAP agent: `fetch_for_report(report_kind)` that runs the right combination of bounded queries
   - For vendor scorecard: returns vendors + open POs in one call
   - For slow-moving stock: returns materials + stock + recent SOs
   - For open commitment summary: returns POs filtered to status_filter='open'

2. **Report engine module** (60 min)
   - New file: `app/reports/engine.py`
   - Three functions: `run_vendor_scorecard(data)`, `run_slow_moving_stock(data, threshold_days=90)`, `run_open_commitment_summary(data)`
   - Each returns `{title, columns, rows, summary}` — same shape as the SAP transaction reports for consistency
   - Pure Python, no LLM in the loop, deterministic

3. **Hub UI** (60 min)
   - New nav item: "Reports" (between Cases and SAP Documents)
   - New page `/reports` — list of available reports, "Run" button on each
   - New page `/reports/<kind>` — shows the report results
   - Reuses the existing `.sap-grid` table styling for consistency

4. **CSV export + audit** (30 min)
   - Same CSV export pattern as SAP UI
   - Audit log entry per report run: kind, queries fetched, row counts, output

5. **Smoke test + screenshot** (15 min)

**Total: ~3.5 hours.** Add buffer for the third report being slightly different shape (two views in one report). Realistic estimate: **5 hours.**

### What NOT to do in v2.7

- Don't build the full report builder UI — no custom-report creation. Three pre-built reports only.
- Don't add scheduling — no "run this report every Monday." Manual trigger only.
- Don't build report-to-report navigation — each report stands alone.
- Don't put the LLM in the analytical loop. Resist the urge.

---

## v2.7.1 — Inbox redesign + fan-business sample emails

Two small polish tasks bundled together. ~2 hours total.

### Inbox redesign — email-client behaviour

**User's friction point at end of session:** *"the inbox has a drop down. Can't you do it like an actual email with the option to arrow and drop down more results. It needs to be a lot cleaner."*

The current inbox page is a list of sample emails with a basic expand-to-read interaction. Make it feel like a real inbox.

**Specific changes (TBD when you sit down to it — try the inbox first to confirm what bugs you):**
- Email rows show: sender, subject, date, preview line. Clickable to expand/collapse.
- Arrow indicator (▶ collapsed / ▼ expanded) so the affordance is visible.
- Maybe: pagination or "show more" if there are many samples.
- Keep the "Process this email" button, but place it inside the expanded view.

**Open question for you:** confirm in one sentence what specifically about the current inbox felt off. Was it the visual layout, the expand interaction, or the process-email flow? Write it here on May 11 before you start.

### Fan-business sample emails — replace IT/software ones

**Current samples include:**
- Salesforce $84k expansion (software licence)
- MacBook Pro replacement (IT hardware)
- MX Keys keyboard request (IT hardware)

**Inconsistency:** the data model is fan manufacturing (367 fan-business materials, fan suppliers, mining/commercial customers). The samples are IT procurement. Demo coherence improves a lot if every sample matches the data domain.

**Proposed new sample emails (you write the bodies, I wire them in):**
1. **B2B fan order — Brisbane Mining Co.** — "Need 8x Industrial Axial Fan 2400mm for new shaft ventilation. Total $19,200. Urgency high." Routes to human review (high-value, KYC verified business customer).
2. **Supplier price update — Premium Motor Co.** — "We're updating prices on AC motor units effective June 1. New prices attached." Routes to human review (price update needs human approval per architectural property — never agent).
3. **Retail consumer enquiry** — "Hi, do you have desk fans in stock? I'd like 2 for my home office." Routes to email draft (low-value, retail).
4. **PO delay — TechCorp Solutions** — "Apologies, the order PO00007821 will be 2 weeks late due to supply chain issues." Routes to SAP queue (PO date update via agent + human approve).
5. **New B2B customer enquiry** — "Acme Industrial Ltd here. We're looking to order 1000 industrial fans for a new factory. Please send a quote." Routes to **compliance queue** (B2B + new customer + high value → KYC required). This is the v2.8 demo trigger.

When you sit down to write these, write them in plain English as if a real customer/supplier sent them. Don't structure them — let the email agent parse them.

---

## v2.8 — KYC compliance layer (expanded with regulatory framework)

### Regulatory framework being modelled (not claimed)

User provided an Australian AML/KYC reference document. We're using the **patterns and terminology** of AUSTRAC's regulatory framework because they're recognisable to enterprise compliance audiences. **We are NOT claiming the demo is actually AUSTRAC-compliant or that a fan retailer is a regulated entity under the AML/CTF Act.** A fan-selling business is not on the Tranche 1 or Tranche 2 list. The demo shows the architectural *pattern* of compliance recognition; the regulatory domain is illustrative.

In the long description and slides, frame it as:
- *"The hub uses the AML/KYC compliance pattern as one example of how its policy engine handles regulated workflows."*
- NOT *"The hub is AUSTRAC compliant."*

### Australian AML/KYC framework (substance)

**Primary legislation:**
- **AML/CTF Act 2006** — administered by AUSTRAC. Governs designated services.
- **AML/CTF Rules Instrument 2007 (No.1)** — technical KYC verification standards.
- **Privacy Act 1988** — 13 Australian Privacy Principles for handling identity data.
- **Tranche 2 reforms (2024)** — extended to lawyers, accountants, real estate agents, dealers in precious metals/stones.

**Core compliance requirements:**
- Customer Identification Procedures (CIP) before delivering designated services
- Risk-based Customer Due Diligence (CDD) and Enhanced Due Diligence (EDD) when triggers fire
- Continuous monitoring of customer activity
- Suspicious Matter Reports (SMRs) to AUSTRAC when red flags appear
- Threshold Transaction Reports (TTRs) for transactions over a threshold (real-world: $10k cash; demo: pick a fan-business-realistic threshold like $100k)
- Seven-year record retention for all compliance decisions

**5 stages of KYC** (the hub recognises and routes through each):
1. Customer identification
2. Verification
3. Risk assessment
4. Ongoing monitoring
5. Compliance reporting

**4 pillars of KYC:**
1. Customer identification
2. Customer due diligence (CDD)
3. Enhanced due diligence (EDD)
4. Continuous monitoring

### How this maps to the hub

The hub's existing architecture handles all of this with the same gating pattern:

| KYC requirement | Hub mechanism |
|---|---|
| CIP — verify customer before serving | Sales agent enriches order with customer record; policy blocks if `kyc_status = none` |
| CDD/EDD risk-based controls | Policy rules trigger different paths based on customer type, value, country, ownership clarity |
| Continuous monitoring | Audit log already captures every interaction; report engine (v2.7) can surface anomalies |
| SMR / TTR threshold reporting | Policy rule fires when transaction > threshold → routes to compliance queue with documentation requirements |
| 7-year record retention | Hub audit log already retains everything (in-memory now; production would be DB) |
| Sanctions / PEP / adverse media screening | Mock flag check on customer record (`sanctions_status`, `pep_status`); demo uses static data |
| Beneficial ownership / UBO | Customer record carries `ubo_verified` flag; if missing on B2B + value > X → block |

This isn't pretending. The hub's gating engine is the right *shape* for compliance recognition. v2.8 demonstrates that by adding KYC as a second policy domain alongside procurement.

### Customer master additions for v2.8

```python
{
    "customer_id": "C00001",
    "name": "Brisbane Mining Co.",
    "customer_type": "business",         # NEW: business | consumer
    "pricing_tier": "TIER-A",             # existing — gives B2B their discount
    "segment": "industrial",              # existing
    "kyc_status": "verified",             # NEW: none | pending | verified | expired
    "kyc_verified_date": "2025-08-14",    # NEW
    "kyc_required_documents": [],         # NEW: populated when status = pending
    "ubo_verified": True,                 # NEW: beneficial ownership confirmed
    "sanctions_status": "clear",          # NEW: clear | flagged | pending
    "pep_status": "clear",                # NEW: clear | pep | family-of-pep
    "country": "AU",                      # existing
    "risk_rating": "low",                 # NEW: low | medium | high (computed)
}
```

### Required documents per KYC tier (per the framework)

When the hub blocks a sale pending KYC, the work item lists exactly what's required. Different tiers, different requirements:

**Standard CDD (B2B, value < $100k):**
- ABN / business registration certificate
- Director ID verification
- Sanctions screening result (auto-generated via mock)

**Enhanced CDD (B2B, value > $100k OR foreign customer OR unclear ownership):**
- All of the above, plus:
- Beneficial ownership declaration (UBO chain)
- Source of funds declaration
- Proof of trading history (3 years)
- PEP screening result
- Adverse media check

**Consumer (B2C, any value):**
- No KYC required (not a regulated relationship)
- BUT: if individual transaction > TTR threshold → flag for SMR-style review (still log, still review, but no document collection)

### Policy rules to encode (you write these in plain English; I translate to YAML)

Pattern from your existing `policies/procurement.yaml`. New file `policies/sales_compliance.yaml`:

```yaml
- id: sales.kyc.b2b_required
  description: "B2B sale to non-KYC-verified customer requires identification"
  when:
    customer_type: business
    kyc_status: [none, expired]
  action: block
  routes_to: compliance_queue
  required_documents: standard_cdd
  severity: block

- id: sales.kyc.edd_required
  description: "B2B high-value sale requires enhanced due diligence"
  when:
    customer_type: business
    value_gt: 100000
    OR:
      kyc_status: [none, expired, pending]
      ubo_verified: false
      sanctions_status: [flagged, pending]
  action: block
  routes_to: compliance_queue
  required_documents: enhanced_cdd
  severity: block

- id: sales.threshold.large_transaction
  description: "Transaction over threshold needs ongoing monitoring flag"
  when:
    value_gt: 100000
  action: flag
  routes_to: human_review
  severity: warn

- id: sales.consumer.passes
  description: "Consumer sales pass through (different regulatory regime)"
  when:
    customer_type: consumer
  action: allow
  severity: info
```

### v2.8 build sequence

1. **Customer master expansion** (45 min)
   - Add `customer_type`, `kyc_status`, `ubo_verified`, `sanctions_status`, `pep_status`, `risk_rating`, `kyc_verified_date`, `kyc_required_documents` to customer master
   - Set sensible defaults for the existing 30 customers (industrial/commercial/service → business; bulk → mixed; add 5 new consumer customers)
   - Mark 2-3 business customers as KYC pending/none/expired for demo variety

2. **Required-documents catalogue** (15 min)
   - `standard_cdd` and `enhanced_cdd` lists per the framework above
   - Living in `app/compliance/kyc.py` as plain Python dicts

3. **Sales agent** (90 min)
   - New file `app/agents/sales_agent.py`
   - Parallel to email agent: parses sales request, looks up customer, looks up materials, calculates total
   - Returns SalesEnrichment with customer KYC profile + risk rating
   - Bounded — no LLM in the policy decisions, only in parsing

4. **KYC policy rules** (45 min)
   - New `policies/sales_compliance.yaml` with rules from the spec above
   - Hook into existing policy engine (it already handles multi-domain)

5. **Compliance queue UI** (90 min)
   - New work item kind: `compliance.kyc_required`
   - Either new "Compliance Queue" page or extend Human Queue with kind filtering — pick whichever's faster
   - Item detail view shows: customer, value, KYC status, required documents (checkbox list, illustrative — not actually accepting documents)
   - Decision actions: approve (mark documents as received), reject, request more info

6. **Audit + smoke test** (30 min)
   - Verify audit log captures full chain
   - Test demo flow: B2B verified → passes; B2B unverified → blocks with correct documents; B2C → passes

**Total: ~5.5 hours.** Buffer for sales intake path being trickier than expected.

### Demo flow for v2.8

1. Show the customer master in SAP (MD04 or via standalone SAP UI's customer view if added) — point out KYC status varies
2. Process the new sample email "Acme Industrial Ltd wants 1000 industrial fans" (the v2.7.1 sample)
3. Sales agent enriches: new customer, business type, KYC status none, value $450k
4. Policy fires `sales.kyc.edd_required` (high-value B2B + KYC missing + UBO unverified)
5. Routes to compliance queue with full enhanced-CDD document list
6. Reviewer opens the item, sees the breakdown
7. Switch to a different sample: Brisbane Mining (KYC verified) ordering same fans → passes through, only spawns SAP queue item for the order itself
8. **The pitch:** "Same hub. Same engine. Same audit chain. Different policy domain. The architectural pattern generalises."

### What NOT to do in v2.8

- Don't build real document upload. The work item lists what's required; humans handle the actual documents off-system.
- Don't integrate real sanctions/PEP APIs. Mock flag check only.
- Don't claim AUSTRAC compliance in code, comments, or pitch materials.
- Don't ship sanctions screening, beneficial ownership verification, AML transaction monitoring as separate domains. The framework lists them; the demo treats them as "fields on a customer record" not "separate workflows."
- Don't break the existing procurement flow. KYC is additive.

---

## Day-by-day suggested schedule

This is a suggestion, not a contract. Adjust as you go.

**May 11 (Mon) — Setup day** (~3 hours)
- Read hackathon rules thoroughly. Pre-existing work disclosure.
- Fill the easy submission fields (title, short desc, tags, GitHub URL) as draft
- Decide hosting: deploy or local-run-only. If deploy, start the deploy now (it'll take time to debug)
- Start v2.7 — data model + agent capability

**May 12 (Tue) — v2.7 + v2.7.1 build** (~7 hours)
- Finish v2.7: report engine, hub UI, CSV, audit
- Smoke test all three reports
- v2.7.1 polish: inbox redesign + write fan-business sample emails
- Screenshot, ship

**May 13 (Wed) — v2.8 build** (~5.5 hours)
- v2.8 KYC: customer master expansion, sales agent, policy YAML, Compliance Queue
- Smoke test
- Screenshot, ship

**May 14 (Thu) — Long description draft** (~3 hours)
- Write the long-form pitch
- Frame the architecture story (compliance recognition layer, three domains, same engine)
- Edit for clarity

**May 15 (Fri) — Slides** (~3 hours)
- 8–10 slide deck
- Title, problem, solution, architecture, demo moment(s), what's next, who built it
- Reuse long description structure

**May 16 (Sat) — Video script + recording** (~4 hours)
- Write 2–3 minute script
- Record screen + narration (Loom / OBS / Windows Game Bar)
- Don't aim for perfect — aim for clear

**May 17 (Sun) — Video editing + buffer** (~3 hours)
- Edit, polish, finalise video
- Catch up on anything that fell behind
- Final form submission preview

**May 18 (Mon, Hybrid Build Day)** — Buffer + final fixes
- Re-record video sections that don't land
- Final form submission
- Test the deploy if hosted

**May 19 (Tue, Demo Day)** — Live demo

---

## Open questions to resolve EARLY (May 11)

These will block you if you don't answer them on day 1.

1. **Pre-existing work rules.** Read the hackathon T&Cs. If pre-existing work must be disclosed but isn't disqualifying, disclose it. If pre-existing work is disqualifying, you have a different problem and need to decide quickly.

2. **Hosted vs local-run-only.** If hosting is required, start deploy day 1. Deploy takes longer than people think.

3. **Demo day attendance.** Are you flying to San Jose May 19, or doing the hybrid online? This affects video planning (longer narrated demo if online; shorter, sharper if you're presenting live).

4. **Gemini API budget.** Make sure you have paid credits, not free-tier. The full demo uses many LLM calls; rate-limiting mid-demo would be catastrophic.

---

## Things explicitly out of scope for the build window

Worth writing down so they don't sneak back in.

- Multi-turn chat memory on the human review page (one-shot is fine)
- Real authentication for the hub (demo session is fine)
- Real SAP integration (the standalone mock SAP service is the integration boundary; that's the demo)
- Multi-tenant support (one demo company, fan manufacturing, that's it)
- Email sending (drafts only, human clicks send — same architectural property)
- Mobile/responsive UI (judges demo on laptops)
- Sanctions API, KYC API, real ABN lookup — flag-based mock is the demo
- More than 3 hub-side reports in v2.7
- More than 1 compliance domain in v2.8

---

## Test checklist before submission (May 18)

Run this end-to-end on May 18 with both servers fresh-started.

**Hub basics:**
- [ ] Both servers boot cleanly (8000 + 8001)
- [ ] Inbox processes Salesforce sample, MacBook sample, MX Keys sample
- [ ] Human queue, SAP queue, Email Drafts populate correctly
- [ ] Audit trail shows full chain for each case

**Chat box on human review:**
- [ ] All 4 suggestion chips work
- [ ] "Vendor on-time rate" returns Premium Motor Co. at 74%
- [ ] "Open POs" returns ME2N60 results
- [ ] Source data table renders below the answer
- [ ] Queries-the-agent-ran section populated

**SAP queue pre-approval:**
- [ ] Open a SAP queue item
- [ ] Click ME2N60 → filters auto-populate from work item
- [ ] Click MB420 → ditto
- [ ] Click VA03 → ditto

**Standalone SAP UI:**
- [ ] Login (any non-empty credentials)
- [ ] MD04 selection → BEARING search → 24 rows, no truncation
- [ ] Export to CSV downloads, opens in Excel cleanly
- [ ] All 5 transactions navigate
- [ ] Log off works

**v2.7 reports:**
- [ ] Vendor scorecard runs, V00309 + V00210 surface as risk
- [ ] Slow-moving stock identifies real candidates
- [ ] Open commitment summary calculates correctly
- [ ] CSV export works on each report
- [ ] Audit log captures report runs

**v2.8 KYC:**
- [ ] B2B sale to KYC-verified customer (Brisbane Mining) → passes
- [ ] B2B sale to non-KYC customer over $100k → blocks with **enhanced CDD** document list
- [ ] B2B sale to non-KYC customer under $100k → blocks with **standard CDD** document list
- [ ] B2C sale (consumer) → passes (no KYC required)
- [ ] Compliance queue shows pending KYC items with required documents
- [ ] Work item detail view shows: customer, value, KYC status, required docs checklist
- [ ] Audit log captures full chain (rule fired, documents listed, decision)

**Graceful degradation:**
- [ ] Kill SAP service → hub still serves all pages
- [ ] SAP page shows "Unreachable" amber status
- [ ] Process an email → routes to human review with note about SAP being down
- [ ] Restart SAP → status flips back to Connected

---

## Pitch positioning (written down so you don't drift)

**Team name:** Just a Planner

**One-line:** Compliance layer between AI agents and SAP. The hub gates every write. Humans approve. Everything audited.

**Architectural slogans (use sparingly):**
- "The LLM is a planner; Python is the judge"
- "Fail-to-human is a feature, not a fallback"
- "Bounded agents need a hub"

**The thing the demo proves:** A compliance recognition layer for agentic AI works the same way it works for human-initiated transactions. Same engine, multiple domains, full audit chain.

**What you're NOT claiming:** You're not claiming AI safety is solved. You're claiming the *gating pattern* is the right architecture for safe enterprise AI deployment. There's a difference.

---

## Fresh rebuild approach (decided May 9, end of pre-build session)

**Decision:** rebuild from scratch on May 11. Use v2.6 codebase as reference only — look at it, don't copy from it. Type everything fresh.

**Reason:** zero ambiguity on the pre-existing-work clause in hackathon rules. Whatever the rule says, you're clean.

**Trade-off accepted:** ~30–40 hours of re-typing work. Compensated for by the fact that all architectural decisions are already made.

### Read-this-first on May 11

Before you write a single line of code:

1. Read this plan again. Skim, don't memorise.
2. Open the v2.6 codebase **read-only** in a separate folder. Reference, not source.
3. Read the hackathon rules. If they explicitly require fresh code with no reference allowed, even visual reference may be a problem — but for most hackathons "design informed by my own prior work" is fine.

### Known bugs from v2.6 you already know how to avoid

Save yourself hours by getting these right on the first try:

- **FastAPI route ordering:** in `sap_service/main.py`, literal-path routes (`/api/material/search`, `/api/material/by-description`, `/api/vendor/by-name`) MUST be declared BEFORE `{id}`-style routes (`/api/material/{material_id}`). FastAPI uses first-match resolution. Forgetting this took us 30 minutes to diagnose.
- **Login form fields:** use `Form(default="")` not `Form(...)` so empty submissions return the form with a friendly error, not a JSON 422.
- **MacBook `'category'` field:** the v2.6 enrichment path hit a KeyError on `'category'` somewhere. We never traced it. Fresh build, structure your enrichment so it doesn't access keys that may not exist.
- **`parsed.items` in Jinja:** dict's `.items()` method shadows accessing a key named `items`. Use `parsed.get('items')` or set a local variable.
- **Decimal in JSON responses:** the SAP service converts Decimals to strings before returning. Do this consistently or you'll hit serialisation errors.
- **mock_inbox + animation:** the v2.2 animation bug — refreshing badges via setInterval caused flicker. Update badges in-place via a single DOM query, not by re-rendering.

### Patterns from v2.6 worth preserving exactly

- **LLM is parser, Python is judge.** Every LLM call returns structured data (JSON). Decisions are pure Python on top of that data.
- **Two-sources-of-truth corroboration.** Inbox agent requires sender match AND reference number match before flagging as a related thread.
- **Bounded query catalogue.** Agent picks from a static dict of named queries with declared argument lists. LLM never writes free-form SAP queries.
- **Fail-to-human is a feature.** When agent enrichment fails (SAP unavailable, lookup misses, ambiguous data), the work item routes to human review with the failure noted. Don't try to recover automatically.
- **Audit log on every decision.** Every agent call, every policy fire, every queue assignment, every human decision gets an entry with `correlation_id` linking it to the case.
- **Shared-secret auth between hub and SAP.** `X-Hub-Token` header. Demo-mode default. Real value via env var.
- **Deterministic data seed.** `random.Random(20260509)` produces identical data every run. Demo never breaks because the data shifted.

### What NOT to rebuild from v2.6

These were dead-ends or duplicates we removed during iteration. Don't recreate them:

- The hub's `/sap/transactions` page. The standalone SAP UI on port 8001 is the only place to browse SAP data.
- The case-aware report panel on the human review page. Replaced by the chat box.
- The v2.3 download-HTML button per-report. CSV export from the SAP UI is enough.

### Suggested fresh-build order (also locked May 9)

Replaces user's earlier order proposal (shells → data → emails → compliance). New order:

**Day 1 (May 11) — Foundations** — Project skeleton, deterministic SAP data, SAP service JSON API, hub HTTP client, audit log + DB. No UI yet, no agents yet.

**Day 2 (May 12) — Agents + policy** — Email parser, SAP enrichment, inbox corroboration, policy engine with KYC rules baked in. Orchestrator wires them. Salesforce $84k case works end-to-end.

**Day 3 (May 13) — Hub UI** — Editorial aesthetic, inbox, three queues, human review with chat box, SAP queue with pre-approval, audit, compliance queue.

**Day 4 (May 14) — SAP UI** — Login, Easy Access, 5 transactions with CSV export, visually distinct grey/blue.

**Day 5 (May 15) — Reports + polish** — Three hub-side reports, fan-business sample emails wired in, polish anything from days 1-4.

**Day 6 (May 16) — Dry-run + bug fix day.** NO new features. Run the demo from scratch twice. Find what breaks. Fix it.

**Day 7 (May 17) — Submission materials** — Cover image, architecture diagram, long description, slides, video script, first video.

**Day 8 (May 18) — Final video, final form submission, final dry-run.**

**May 19 — Demo day.**

The Day 6 "no new features" rule is the discipline that wins. Most hackathon teams ship buggy demos because they kept building until the last second. You ship a clean demo because you stopped building and started fixing.

---



These came in after the main plan was written. Brief capture only — full design conversation deferred to build window.

### 1. Hub UI redesign — SAP-flavour aesthetic

**User quote:** *"We should do an interface similar to SAP too - keep the colour scheme."*

Currently the hub uses an editorial cream/serif aesthetic. User wants the hub to share more visual DNA with the SAP UI (grey/blue, sans-serif, dense). Worth exploring during build window — but consider whether the *contrast* between hub and SAP is itself a feature ("two distinct apps, two distinct visual languages"). Don't redesign the hub before answering that question. Could go either way.

### 2. Queue highlight / overnight summary dashboard

**User quote:** *"a QUEUE highlight - basically overnight sales orders that came in, purchase orders, internal emails, purchase orders, sales order questions - just a summary."*

A dashboard view: when a procurement person logs in in the morning, what happened overnight. Counts and quick-jump links. Probably lives on the hub home page or replaces the current Inbox landing.

This is a fourth hub-side surface (alongside the three reports in v2.7). Decide during build window whether it ships in v2.7 alongside reports, or v2.7.2 polish, or after v2.8. Prioritise after v2.8 unless time permits.

### 3. Better fan-business sample emails (expansion of v2.7.1 list)

**User quote:** *"emails we're using that are auto generated need to focus on real issues - ie - customer asking about pricing, supplier confirming a part number and pricing, new client looking to purchase 30 fans but no KYC or pricing, etc"*

Adds richer scenarios beyond the 5 already listed in v2.7.1:
- Customer asking about pricing (request for quote)
- Supplier confirming a part number and pricing (purchase confirmation)
- New client looking to purchase fans without KYC or pricing established (B2B intake → KYC trigger)

Already aligned with the v2.7.1 list — these are variants of "B2B fan order" and "new B2B customer enquiry." Write these on May 11/12 when you sit down to draft them. Aim for 5-8 distinct scenarios total.

---

## Final note — written for a tired you on May 11

If you're tired when you sit down on May 11, **don't start coding immediately.** Read this document first. Pick the smallest thing on the day's list. Do that one thing. Then assess.

The build window is 8 days. That's a lot. Don't burn day 1 by trying to do day 5's work.

You've already shipped a substantial demo. v2.6 is enough to win on its own. v2.7, v2.7.1, v2.8 and the late-capture ideas make it better. They are *additions*, not requirements. If something blows up and you fall behind, **v2.6 is still a defensible submission.**

Discipline against momentum. You've got this.
