"""Sample emails — v2.17.

New architecture: agent auto-creates SOs on inbound order arrival.
Hub becomes the fulfilment/confirmation workspace.
"""

SAMPLE_EMAILS: list[dict] = [
    {
        "label": "B2B online order — all in stock (clean path)",
        "summary": "Brisbane Fan Distributors ordered online. Pricing matches our portal (it should — they ordered through it). Hub picks up the SAP-created SO → human confirms → customer confirmation drafted.",
        "body": """From: orders@brisbanefandist.com.au
To: sales@fanco.com.au
Subject: Online order BFD-2026-04-117 — confirmation request

Hi Fanco Sales,

Order placed via the online portal:

- 20 x Ball Bearing 25mm (material 10000188) @ $19.22 ea
- 8 x Sleeve Bearing 20mm (material 10000200) @ $16.82 ea
- 5 x Motor Mounting Bracket Heavy (material 30000905) @ $52.00 ea

Total: $778.96 AUD
Customer ID: C00001
PO Reference: BFD-2026-04-117
Standard freight to Brisbane DC.

Pat O'Connor
Brisbane Fan Distributors
""",
    },
    {
        "label": "Consumer online order — out of stock, PO inbound",
        "summary": "Retail consumer ordered online. Stock = 0 but an inbound PO has ETA. Hub picks up SO → human confirms with ETA = PO ETA + 2 days. Customer email shows the wait.",
        "body": """From: john.smith@gmail.com
To: sales@fanco.com.au
Subject: Online order #WEB-2026-04-44219 — replacement blade

Hi,

Order placed via fanco.com.au:

- 2 x Replacement Blade 600mm (material 10000245) @ $34.15 ea

Total: $68.30 AUD
Customer ID: C00500 (retail account)
Delivery: 14 Oak Street, Brisbane QLD 4000

Cheers,
John Smith
""",
    },
    {
        "label": "Supplier confirmation — price increase + lead time delay",
        "summary": "Supplier confirms our PO but bumps AC Motor 3000W price $799 → $849 + lead time +14 days. Hub computes % delta, routes to human, three writes pending (material master price + lead time + existing PO line patched).",
        "body": """From: accounts@premiummotorco.com.au
To: procurement@acme.com
Subject: PO00007821 confirmation — pricing & lead time amendment

Hi procurement,

Confirming receipt of PO00007821 for AC Motor Unit 3000W. Two amendments:

1. 2026 pricing has been finalised — list price increases from $799 to $849 AUD per unit (effective 1 May 2026).

2. Production backlog means lead time on this material extends by 14 days from the current 21-day standard (new effective lead time: 35 days).

Please update your system. We've adjusted the delivery date on the existing PO accordingly.

Premium Motor Co. — Accounts
""",
    },
    {
        "label": "Customer chasing existing order — needs ETA reply",
        "summary": "Customer asks for an update on their SO. Hub auto-pulls the SO + linked inbound PO → drafts response with dispatch = PO arrival + 48hr. Human reviews + sends.",
        "body": """From: pat.morgan@acme.com
To: sales@fanco.com.au
Subject: ETA on SO04500250 please?

Hi Fanco,

Could you give me an update on when SO04500250 will dispatch? We're tracking orders for the production schedule and need a firm date.

Thanks,
Pat Morgan
""",
    },
    {
        "label": "B2B online order — ship-in-full, 2 in stock + 3 need POs",
        "summary": "5-line B2B order. 2 materials in stock, 3 out (different suppliers). Ship-in-full = whole SO waits. Hub triggers Purchase Creation (vendor-grouped) + customer email.",
        "body": """From: procurement@cooltechhvac.com.au
To: sales@fanco.com.au
Subject: Online order CTH-Q2-2026-0042 — bulk order

Hi Fanco,

Online order placed for CoolTech HVAC project work:

- 25 x Ball Bearing 25mm (material 10000188) @ $19.22 ea
- 12 x Sleeve Bearing 20mm (material 10000200) @ $16.82 ea
- 8 x AC Motor Unit 3000W (material 30000901) @ $799.00 ea
- 6 x DC Motor Unit 1500W (material 30000903) @ $542.00 ea
- 4 x EC Motor Drive Controller (material 30000904) @ $325.00 ea

Total: $14,165.34 AUD
Customer ID: C00102 (CoolTech HVAC)
PO Reference: CTH-Q2-2026-0042
Shipping: ship-in-full to Brisbane warehouse

Sarah Chen
CoolTech HVAC — Procurement
""",
    },
]
