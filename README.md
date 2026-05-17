# The Approval Hub

**Team:** Just a Planner · **Track:** Agent Security & AI Governance (Track 1)

**Submission:** lablab.ai TechEx — Transforming Enterprise Through AI Hackathon · May 11–19, 2026

A compliance layer between AI agents and SAP. The hub gates every agent write. Humans approve. Everything audited. Same engine handles procurement writes, sales-side KYC compliance, and any future policy domain.

**License:** MIT (see [LICENSE](LICENSE)). Code is open source.

**Pre-existing work disclosure:** Architectural design, initial codebase, and supporting documentation were drafted by the solo participant prior to the build window with the assistance of Claude (Anthropic) as a coding partner. During the build window (May 11–19), the project is being deepened with new compliance domains, analytical reports, and presentation materials. All work is original to this team; no code is sourced from third-party projects.

---

## What's new in v2.11 — refined SAP queries + MD04/ME23N rebuild

**The architectural point:** SAP is the data hub. The hub is the *refinement
layer*. Generic data dumps from SAP are negative-value over going to SAP
directly. The hub earns its place by turning raw SAP data into decision-useful
answers — not by pulling 813 stock rows when the reviewer asked one question
about one material.

**What's new:**

  * **Refined Ask SAP query catalogue.** Replaced the old "report" queries
    (which dumped all 367 materials, all 400 POs, all 813 stock rows) with
    six case-aware refined queries:
      * `stock_check(material)` → "65 on hand across 3 plants, sold 17 in 90d"
      * `vendor_performance(vendor, year)` → "74% on-time, escalation recommended"
      * `vendor_open_pos(vendor, exclude_po)` → "10 other POs, $133k pending, no conflicts"
      * `po_detail(po_id)` → header + every line (ME23-style summary)
      * `material_detail(material)` → full ERP record + preferred vendor
      * `recent_sales(material, days)` → demand summary
    Each returns a structured answer + key metrics + a short sample of supporting
    rows. The LLM planner system prompt is updated with explicit guidance:
    *"You CANNOT request raw data dumps."*
  * **Metrics tiles** render between the answer and the source data on the
    Ask SAP chat panel — at-a-glance highlights instead of haystacks.
  * **MD04 rebuilt as a single-material drilldown.** Matches the real MD04
    layout: header band (Material / Description / MRP Area / Plant / MRP type
    / Material type / Base unit), Header/Stock/Days/Periods tabs, and a
    chronological MRP-elements grid with Stock-on-hand pinned at top followed
    by inbound POs and outbound customer orders. Each row has a running
    available-qty column. Click any PO row → ME23N. Click any customer order
    row → VA03.
  * **ME23N (Display Purchase Order).** New dedicated SAP transaction matching
    the real ME22N/ME23N layout: NB Standard PO title bar, sub-toolbar,
    header band (vendor + doc date), line item grid with the standard 12 columns
    (S / Itm / A / I / Material / Short Text / PO Quantity / O. / Delv. Date /
    Net Price / Cu. / Per). Material codes are clickable through to MD04.
  * **Hub Recommended Action** now includes an *"Open PO00007821 in ME23N"*
    deep-link button so reviewers can verify the PO before approving.
  * **SAP audit deep-links** now route to the specific PO (ME23N) for date
    updates and the specific material (MD04) for price updates, instead of
    the generic transaction list pages.

## What's new in v2.10 — review-friendly approval loop

**The architectural point:** the human reviewer should see *what Approve
would actually do* before clicking, and clicking Approve should *close the
loop* — not require a second trip to the SAP Queue.

**What's new:**

  * **8-digit numeric material codes** throughout the system (10000001 –
    10000367), matching real SAP. Readable descriptions preserved.
  * **Recommended Action callout** on every Human Review page, showing
    exactly what Approve will do — e.g. *"Change delivery date on lines 10,
    20, 30, 40 of PO00007821 from 2026-04-15 → 2026-05-15"*. Action kind
    surfaced explicitly.
  * **Approve-in-hub executes SAP write.** When the reviewer approves a case
    with a pending SAP write linked, the hub chains the execution
    automatically. One click, audit-logged.
  * **SAP UI reflects hub-approved changes.** Legacy and generated POs both
    mutate in place when the hub posts an update, so MD04/ME2N60/ME23N show
    the new dates immediately on refresh.
  * **SAP UI refresh button + back-to-hub link.** Every result page has a
    one-click Refresh and a purple "View hub case" deep-link when navigated
    from the hub.

## What's new in v2.9 — fan-business rename

Renamed all customer master, vendor master, materials, and sample emails to
a coherent fan-business demo:

  * **Customers (35):** distributors (Brisbane Fan Distributors, Pacific Fan
    Wholesale), HVAC contractors (Cooltech HVAC, Brisbane Ventilation Group),
    retail chains (Big Discount Home Stores, Discount Fan Outlet), fan
    service shops (Nationwide Fan Service, Coastal Air Solutions), and
    retail consumers (John Smith, Sarah Chen, etc.). Three demo triggers
    preserved: C00005 KYC expired, C00204 KYC pending, C00305 never KYC'd.
  * **Vendors (25):** all fan-parts suppliers. Motor manufacturers (Premium
    Motor Co. — 74% on-time, the demo's poor-performer driver), bearings
    (Kingfisher Bearings 99%), blades (BladeWorks, Apex Aluminium, Allied
    Fan Castings 78%), capacitors, switchgear, frames, fasteners, packaging,
    coatings, freight.
  * **Sample emails rewritten:** bearings spare-parts request, motor quote
    drift ($898 vs $799), capacitor quote drift via inbox corroboration
    (Q-CAP-44219), Premium Motor 30-day delay, Allied Sheet Metal price
    update, plus the four sales-side scenarios.


## What's new in v2.8 — KYC compliance layer

The hub now generalises beyond procurement writes. Same engine, same audit
chain, new policy domain: **sales-side KYC compliance.**

**The architectural point:** the hub doesn't *do* KYC. The hub *recognises
when KYC is required* and routes accordingly with a deterministic document
checklist. Real KYC happens off-system; a reviewer marks documents received
to release the sale.

**What's new:**

  * **`/api/process-sale`** endpoint with a parallel `sales_agent` that parses
    a sales-intake email, resolves the customer in SAP, computes total value,
    and runs `kyc.assess_kyc_requirement()` (pure Python, no LLM).
  * **`app/compliance/kyc.py`** — STANDARD_CDD (3 docs) and ENHANCED_CDD
    (8 docs) catalogues, modelled on the Australian AML/CTF Act 2006 framework
    patterns. *Note: we use the patterns and terminology, we don't claim
    AUSTRAC compliance.*
  * **Compliance Queue** — fourth queue alongside SAP / Human / Email Draft.
    Items list required documents, customer KYC profile, sale value, and the
    deterministic reason policy fired.
  * **Customer master expanded** — every customer now has `customer_type`
    (business/consumer), `kyc_status`, `ubo_verified`, `sanctions_status`,
    `pep_status`, `risk_rating`, `kyc_verified_date`. 5 retail consumer
    customers added (C90001-C90005). 3 demo triggers: C00005 Pacific
    Ventilation Group (expired KYC), C00204 Discount Fan Outlet (pending),
    C00305 Coastal Air Solutions (none).
  * **Four sales-side sample emails** demonstrating: pass-through (Brisbane
    Fan Distributors verified), standard CDD block (Pacific Ventilation
    Group expired), enhanced CDD block (Acme Industrial Fans new $450k),
    consumer pass-through (John Smith retail).

### v2.8 demo flow

1. Inbox → click **"Sale: NEW B2B customer high value — Acme Industrial Fans"** (teal tag)
2. Process through Hub (sales pipeline button)
3. Result: blocked, decision `kyc_required`, tier `enhanced_cdd`
4. Click into **Compliance Queue** (crimson badge "1")
5. Open the Acme item — see the full breakdown:
   - Banner: *"Enhanced Customer Due Diligence (EDD) required"* with reason
   - Customer profile: NONE KYC, UBO unverified, sanctions pending
   - 8 required documents catalogued by category (identity / ownership / screening)
6. **The pitch:** *"Same hub. Same engine. Different policy domain. The hub
   recognised this $450k sale to a new customer needs Enhanced CDD with these
   specific documents. The LLM parsed the email; Python decided the rules.
   Full audit chain captures every step."*

## What's new in v2.7 — hub-side analytical reports

Three deterministic Python reports built on raw SAP data. **The LLM is never
in the analytical loop** — reports are reproducible across runs.

  * **Vendor scorecard** — ranks vendors by open commitment + on-time
    reliability. Demo highlight: V00309 Premium Motor Co. surfaces as HIGH
    risk (74% on-time, $365k open commitment).
  * **Slow-moving stock** — materials with stock value > $1000 and no sales
    in 90 days. Inventory write-down candidates.
  * **Open commitment summary** — two views in one report: by vendor + by
    material group. Cash flow planning.

Each report has CSV export. New nav item **Reports**. New page
`/reports/<kind>` with summary tiles, sortable table, risk-flag highlighting.

Architecture: SAP service exposes `/api/bulk/...` endpoints for raw data
fetching. The hub's report engine (`app/reports/engine.py`) joins/computes
in pure Python. Each report run is audit-logged with a correlation ID.

## What's new in v2.6 — chat with SAP, drop the duplicate hub-side SAP UI

The hub now talks to SAP through two purpose-built surfaces, neither of
which duplicates the standalone SAP UI:

  * **Ask SAP — chat box on human review pages.** Replaces the v2.3-2.5
    case-aware report panel. The reviewer types a free-text question; the
    SAP agent picks ONE bounded query from a small catalogue
    (lookup_vendor / lookup_material / MD04 / VL06G / VA03 / ME2N60 /
    MB420), runs it deterministically against the SAP service, and returns
    answer + queries-run + sample data. **The LLM picks; Python executes.**
    Same architectural property as the inbox agent's two-sources-of-truth
    flow — *"the LLM is parser; Python is judge."*

  * **Pre-approval verification on SAP Queue items.** Before approving a
    SAP write (`update_po_date`, `update_material_price`, `create_pr`),
    the reviewer can click ME2N60 / MB420 / VA03 to run a structured
    report with filters auto-populated from the work item's payload —
    e.g. ME2N60 with `vendor_filter` set to the PO's vendor and
    `status_filter=open`. *"Are there other open POs against this vendor
    for this material? If not, my date update is safe to post."*

Two surfaces, two purposes, no duplication.

### What got deleted

  * The hub's `/sap/transactions` page is **gone**. The standalone SAP UI
    on `localhost:8001` is the only place to browse SAP data freely.
  * The "SAP" link in the hub's nav is **gone**. (SAP Documents stays —
    that's the audit-record-of-writes page, which is hub-internal data.)
  * The case-aware report panel on human review pages is **replaced by
    the chat box**.

### Why this matters architecturally

In v2.3-2.5 the hub had two ways to reach SAP from the human review page:
canned report buttons (case-aware) and the standalone SAP UI (free
browsing in another tab). Two ways to do the same thing isn't elegant.

v2.6 makes the choice explicit:
  - Need to browse SAP freely? → standalone SAP UI on port 8001
  - Need to ask a specific question about this case? → chat box (agent
    runs ONE query)
  - Need to verify before approving a SAP write? → pre-approval reports
    on the SAP queue item

Each surface has a single, defensible purpose. The chat box is the
moment a CISO actually *sees* the bounded-agent property at work — the
reviewer types a question, the agent responds with an answer AND the
specific query it picked AND a sample of the source data. *"I can see
exactly what the agent looked at."*

### Demo flow (v2.6)

1. Process the Salesforce $84k case (Inbox → click sample → process)
2. Open the human review item that spawned
3. Scroll down to the "Ask SAP" chat box
4. Click the chip "vendor on-time rate" → the question fills in
5. Hit "Ask SAP". Agent answers: *"Vendor V00309 — Premium Motor Co.:
   on-time rate 74%, payment terms NET30, currency AUD."* Below:
   *"QUERIES THE AGENT RAN: lookup_vendor — vendor_name_or_id=V00309
   → 1 row(s)"* and a sample data table.
6. Click "other POs with vendor" chip → agent runs ME2N60, returns 132
   rows (the open POs across all vendors).
7. Open the SAP Queue → click any pending item → click ME2N60 →
   pre-approval check populates filters from the work item.
8. Open `localhost:8001` in another tab → log in → browse the same data
   independently from the hub.

That's the full v2.6 walk-through.

## What's new in v2.5 — SAP gets its own user interface

The standalone SAP service from v2.4 was a backend with no UI. v2.5 adds
**the SAP UI itself** — open `http://localhost:8001` in a browser, log in,
and you're inside a faux-SAP application that looks and feels distinctly
*not the hub*.

What you get:

  * **Login screen** with `User · Password · Client · Language` fields and
    a "Log On" button. Demo mode — any non-empty credentials work. Sets a
    session cookie. The separate authentication boundary is the point —
    real SAP has its own identity, separate from any application calling
    its API. The hub authenticates as itself (via the `X-Hub-Token` shared
    secret); humans authenticate separately when they browse SAP directly.

  * **SAP Easy Access home** with a tree of menu folders (Favourites with
    your 5 transactions expanded, plus collapsed Logistics / Sales and
    Distribution / Materials Management / Production), stat tiles for the
    master data (367 materials, 25 vendors, etc.), a quick-access table
    of transaction codes, and a system status panel.

  * **Selection screens** for each transaction (MD04 / VL06G / VA03 /
    ME2N60 / MB420). Same fields as the hub's filter popout, but in real
    SAP "selection screen" form — `Execute (F8)` button, `Back` button,
    leave fields blank to see all records. Run, see results in a dense
    monospace data table with alternating row stripe.

  * **Visually distinct** — sans-serif (Segoe UI), grey-blue colour
    palette, dense layout, looks like SAP GUI. When you have the hub
    open in one tab and SAP in another, they look like genuinely separate
    applications.

### How to run v2.5

Same two terminals as v2.4. Hub on port 8000, SAP service on port 8001.

**To use the new SAP UI:** open `http://localhost:8001` in a browser tab.
You'll be redirected to the login screen. Log in with any non-empty user
and password (e.g. `JLAWR` / `demo`) — the credentials don't matter, the
session boundary is the point.

The hub at `http://localhost:8000` continues to work as before, talking
to the SAP service via the JSON API on the same port.

### The demo flow

1. Open the hub in tab A: `http://localhost:8000`
2. Open SAP in tab B: `http://localhost:8001` → login as JLAWR
3. Show the hub's SAP page (`/sap/transactions`) — *"this is the hub's
   view of SAP data"*
4. Switch to tab B — *"this is SAP itself, separate process, separate
   login, you can see it lives at localhost:8001"*
5. In tab B, click ME2N60 → set vendor filter to V00309, status to open,
   Execute. *"This is what a procurement manager actually sees: 9 open
   POs against our worst-performing vendor."*
6. Switch to the audit log in tab A. Show that the hub's SAP enrichment
   calls are logged with the same X-Hub-Token authentication used for
   every read. *"Hub authenticates separately. Human users authenticate
   separately. Two identities, two audit trails."*

This is the moment that lands hardest with a CISO. The boundary isn't
hand-waved; it's two browser tabs, two URLs, two sessions, two visual
languages. You can point at it.

## What's new in v2.4 — standalone SAP service + MD04 launcher

The mock SAP is now a **separate process**. Where v2.3 imported `mock_sap`
as a Python module inside the hub, v2.4 runs it as its own FastAPI service
on port 8001. The hub talks to it over HTTP.

```
┌─────────────┐     X-Hub-Token: <secret>     ┌──────────────────┐
│  The Hub    │  ─────────────────────────▶   │  Mock SAP        │
│  port 8000  │                                │  port 8001       │
│             │  ◀─────────────────────────   │  separate process│
└─────────────┘     JSON responses             └──────────────────┘
```

This is genuinely an architectural change, not a rearrangement. Every
master-data lookup, every report run, every write goes over HTTP. The hub
authenticates with a shared secret (`X-Hub-Token` header). The audit log
records every interaction.

What this gets you:

  * **Real boundary.** When a CISO asks *"how does the hub talk to SAP?"*,
    the answer isn't *"it imports a Python module"*. It's *"HTTP, audited,
    authenticated, with graceful degradation if SAP is unreachable."*
  * **Demonstrable resilience.** Stop the SAP service mid-demo and watch
    the hub keep running — enrichments return empty, the SAP UI shows a
    visible "unreachable" banner, the policy engine routes to human review.
    *Fail-to-human is now a property you can demonstrate, not just claim.*
  * **Independent deployability.** Mock SAP can be replaced with a real
    SAP integration adapter (RFC, OData, BAPI) without touching the hub.
    The contract is HTTP; what's behind it is replaceable.

### How to run v2.4

Two terminal windows. Both `cd` to the project folder.

**Terminal 1 — SAP service (port 8001):**
```
uvicorn sap_service.main:app --reload --port 8001
```

**Terminal 2 — Hub (port 8000):**
```
set GEMINI_API_KEY=...
set GEMINI_MODEL=gemini-2.5-flash-lite
uvicorn app.main:app --reload --port 8000
```

The hub auto-detects the SAP service at `localhost:8001`. To customise:

  * `SAP_SERVICE_URL` — base URL (default `http://127.0.0.1:8001`)
  * `SAP_HUB_TOKEN` — shared secret (default `demo-shared-secret-change-me`).
    Must match between hub and SAP. If you change it, set the same value in
    BOTH terminal windows.

### MD04 redesigned as a launcher

The MD04 home no longer auto-loads 367 materials on first visit. Instead
it presents a search box, three category tiles (FERT / HALB / HAWA), and
quicklinks to the four reports. Type a material id, description, or keyword
to search. Click a category to drill into that material type. The data only
loads when the user is in control of what they're asking for.

The status panel on the left now shows live SAP service info — material
count, data version, service URL. If SAP is down, the panel switches to an
"Unreachable" indicator and shows a banner explaining the failure mode.

## What's new in v2.3 — SAP transaction screens + case-aware reports

The mock SAP just got real depth. Where v2.2 had ~6 hardcoded materials, v2.3
generates a connected fan-business dataset:

  * **367 materials** across FERT (finished fans), HALB (sub-assemblies),
    HAWA (spare parts) — real SAP material types
  * **25 vendors**, **30 customers**, **3 plants**, **10 storage locations**
  * **100 BOMs** (industrial fans get 10–15 components, domestic fans 4–6)
  * **500 sales orders**, **443 deliveries**, **400 purchase orders**, **813
    stock rows** — all internally consistent (SOs reference real materials and
    customers, POs reference real vendors, BOMs reference real components)
  * Deterministic seed (`20260509`) — same data every demo run
  * Two deliberately-poor vendors (V00309 Premium Motor Co. at 74% on-time,
    V00210 TechCorp at 78%) so reports surface real anomalies

A new **SAP** nav item opens an SAP Easy Access-style page with five
transactions:

  * **MD04** — Material Search (default home, browse 367 materials)
  * **VL06G** — In-transit deliveries
  * **VA03** — List of sales orders
  * **ME2N60** — Purchase order history
  * **MB420** — Stock on hand by plant + storage location

Each report has a filter popout matching real SAP selection screens. Each
generates a downloadable standalone HTML file (no server needed to view).

The **human review page now has a "Run SAP report — case-aware" panel**.
The reviewer clicks any of the 5 transaction codes and the report runs with
filters auto-populated from the case context (material under review). Result
appears inline; click "Open in full SAP" for the full screen, or "Download
HTML" for a self-contained file. Every report run is audit-logged with
correlation id `report-{case_id}`.

The architectural property worth pointing at: **every report is a typed
Python query against generated data**. The LLM never decides what to fetch
or how. The reviewer picks the transaction; the agent runs the bounded
query; the hub renders the result. Same pattern as the inbox agent's
two-sources-of-truth — *the LLM is a parser; Python is the judge*.

## What's new in v2.2 — the inbox agent

A third agent: the **Inbox Agent**. When an email arrives, the inbox agent
searches the email corpus for prior correspondence using a strict
**two-sources-of-truth** rule:

  1. **Sender match** — exact email address (case-insensitive)
  2. **Reference match** — at least one PO/Invoice/Quote/OC number from the
     current email appears in the subject or body of a corpus email

If either gate fails, the email isn't considered related. No partial matches,
no narrative-style relationships. The LLM extracts reference numbers; Python
decides what corroborates.

This catches a class of errors SAP enrichment can't: *services and
non-catalogued items have no SAP master data*. The new Salesforce sample
demonstrates — a $84k quote arrives citing `Q-SFDC-44219`, the inbox finds
the original quote at $79,200 with the same reference, and the human
reviewer sees the 6% drift surfaced as a flag with the source email
embedded verbatim.

The reviewer page now shows three evidence streams stacked:
- **Teal** — SAP enrichment (master data, contract pricing)
- **Amber** — Inbox corroboration (related emails, drift flags)
- **Reviewer brief** + policy violations with source attribution
  (Rule / SAP / **Inbox**)

Every related email is shown verbatim with the matched reference highlighted.
The reviewer can verify the source themselves rather than trusting a summary.

## What's new in v2.1 (small fixes from the first v2 build)

- **Inbox textarea clears after Process.** No more accidentally re-running
  the same email three times in a row.
- **Queue pages default to "Pending."** Completed items don't clutter the
  active view, but a Pending / Completed / All toggle keeps history one
  click away.
- **Pipeline stays visible after Process.** A CSS bug in the original v2
  was leaving stages at opacity 0; you'd see queue counts go up but the
  pipeline panel looked empty. Fixed.
- **Cases tab.** A new `/cases` view lists every email that's flowed
  through the hub with its lifecycle status (Awaiting Human / Executing /
  Closed). Click any row for the full case detail.
- **Badges update in place.** No more full-page reload after Process — the
  pipeline result you just generated stays on screen while the masthead
  badges and queue tiles update silently.

## What's new in v2 (vs v1)

- **Three queues, not one.** SAP write actions, human review items, and
  email drafts are now separate work-item queues. One email can spawn
  multiple work items across queues.
- **Enrichment-then-decide.** The SAP agent reads master data *before* the
  policy engine evaluates. Spending violations now surface concrete data
  points like *"Email price $2,899 is 3.6% above 2026 contract price"*
  instead of a generic "needs review."
- **Editable + sendable drafts.** Every drafted email is reviewed and sent
  by a human — the draft agent has no SMTP client. Containment is
  architectural, not advisory.
- **No bulk operations.** The SAP agent's `WRITE_CATALOGUE` lists every
  write it can do. Bulk writes don't exist; if it's not in the dict, the
  agent can't do it.
- **Tamper-evident audit.** Each entry has a monotonic sequence number
  and a SHA-256 content hash. The `verify-chain` button on the audit page
  walks the log and detects gaps or hash mismatches. A `backup_to_remote()`
  stub is wired in for periodic flush to immutable storage.
- **Case lifecycle.** Each email becomes a Case with status (open →
  enriching → awaiting_human → executing → closed) and a full timeline
  view at `/case/<id>`.

## Architecture

```
   Email body (paste / API)
            │
            ▼
   ┌─────────────────────┐
   │ Email Agent (LLM)   │  → ParsedEmail (intent, items, refs to PO/material)
   └─────────┬───────────┘
             ▼
   ┌─────────────────────┐
   │ Hub creates Case    │
   └─────────┬───────────┘
             ▼
   ┌─────────────────────┐
   │ SAP Agent · enrich  │  → SAPEnrichment (materials, POs, vendors,
   │  (read-only)        │      flags, not_found notes)
   └─────────┬───────────┘
             ▼
   ┌─────────────────────┐
   │ Policy Engine       │  → PolicyEvaluation
   │  • YAML rules       │      (deterministic + enrichment-derived rules)
   │  • SAP flags as     │
   │    rule sources     │
   └─────────┬───────────┘
             ▼
   ┌─────────────────────────────┐
   │ Hub spawns work items       │
   └──┬───────┬──────────┬───────┘
      │       │          │
      ▼       ▼          ▼
   SAP    Human       Email Draft
   Queue  Queue       Queue
      │       │          │
   write   decide     edit + send
   (typed)  (human)    (human)
      │       │          │
      └───────┴──────────┘
              ▼
        Audit Log
   (sequenced + hashed)
```

The agents never talk to each other. They only talk to the hub. The hub
is the only thing that decides.

## Components

- `app/agents/email_agent.py` — parses raw emails into ParsedEmail
- `app/agents/sap_agent.py` — `enrich()` (read-only evidence) + `execute_write()` (typed writes only)
- `app/agents/email_draft_agent.py` — composes drafts; **cannot send**
- `app/agents/reviewer.py` — produces reviewer briefs
- `app/policy/engine.py` — YAML rule evaluator + enrichment-derived rules
- `app/orchestrator.py` — the Hub: case lifecycle, work-item spawning, audit
- `app/mock_sap.py` — material master, PO records, vendor master, contract pricing
- `app/audit.py` — sequenced + hashed audit, chain-verify, backup hook
- `app/main.py` — FastAPI app + routes
- `policies/procurement.yaml` — live-editable rule set

## Run

```bash
# 1. Get a Gemini API key from https://aistudio.google.com/app/apikey
# 2. Install deps
pip install -r requirements.txt

# 3. Set env (Windows Command Prompt)
set GEMINI_API_KEY=your_key_here
set GEMINI_MODEL=gemini-2.5-flash

# 4. Run
uvicorn app.main:app --reload --port 8000

# 5. Open http://localhost:8000
```

## Demo flow (≈ 3 minutes)

1. **Open the inbox** — three queue tiles up top show live counts
2. **Process Sample 1** (Logitech keyboard + mouse) — auto-approve. Watch the
   pipeline: extract → enrich (matches SAP master) → policy passes → spawns 1
   SAP write item + 1 email draft
3. **Open the SAP queue**, click the create_pr item, click *Approve & execute
   in SAP*. Button animates → green tick → SAP doc ID appears
4. **Process Sample 2 — the money shot** (MacBook Pro at $2,899). Watch
   enrichment surface "Email price 3.6% above 2026 contract price." Routes to
   human review.
5. **Open the Human queue**, click in. The teal *SAP findings* block appears
   above the brief, with the actual contract price and the discrepancy
   highlighted. Reviewer has concrete evidence to push back to the supplier.
6. **Open the Email Drafts queue**, click any draft — edit subject/body, hit
   Send. The mock send records the final text in the audit trail.
7. **Open Audit Trail**, click *Verify chain* — chain-of-hashes integrity
   check, useful for compliance demos.
8. **Open Policy** to show YAML is live-editable — change a threshold, save,
   re-run an email to see the new rule fire.

## Extending

- **Real SAP**: swap `app/mock_sap.py` for HTTP/RFC calls to your SAP. Same
  function signatures.
- **Real email in/out**: replace the inbox paste with an IMAP/Graph poller
  calling `orchestrator.process_email(body)`. Replace `send_email_draft()`
  with a real send path.
- **Real audit backup**: implement `audit.backup_to_remote()` against your
  immutable store of choice (S3 with object lock, append-only log, etc.) and
  schedule it.
- **More verticals**: one YAML per vertical (AP, expenses, HR). Pick at
  runtime based on classified intent.

## Notes

- SQLite at `hub.db`. Reset via the UI or `rm hub.db`.
- Policy YAML hot-reloads on every email — no restart needed.
- LLM calls retry once on bad JSON, then raise.
- All Gemini calls use JSON mode (`response_mime_type=application/json`).
- The model name is configurable via `GEMINI_MODEL` env var. Free-tier keys
  generally work with `gemini-2.5-flash`.
