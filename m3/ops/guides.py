"""Outreach guides for Sam's supplier & financing conversations.

Practical, why-it-matters guidance — not sales scripts to read verbatim.
Every question maps to a structured field on the company/program record, so
answers collected on a call can be saved once, in the record, without
duplicate entry. Nothing here authorizes sending anything automatically:
Sam (or the owner) decides what to send, every time.
"""

from __future__ import annotations

GUIDES: list[dict] = [
    {
        "key": "supplier_relationships",
        "title": "Supplier relationships — opening accounts & credit",
        "purpose": (
            "M3 Supply is a product reseller without owner-funded working capital. "
            "A supplier relationship only becomes useful when we know: can we buy, "
            "on what credit, at what pricing, and can they deliver the way "
            "government buyers require?"
        ),
        "opening": (
            "\"Hi, I'm Sam with M3 Supply LLC, a Nebraska product reseller. We bid on "
            "government, school, and institutional product purchases and we're building "
            "our supplier network. I'd like to open a reseller account and understand "
            "how your company works with resellers like us.\""
        ),
        "questions": [
            ("Do you accept new reseller accounts, and what does the application require?",
             "Establishes whether a relationship is possible at all — record under Applications."),
            ("Do you offer business credit terms (Net-30/45/60)? What are the requirements — credit references, D-U-N-S, time in business?",
             "Supplier credit is one of our two funding paths. Approved terms and limits go on the supplier record; advertised terms are NOT approved terms."),
            ("Is a personal guarantee or personal credit check required?",
             "Company policy: no personal guarantees and no personal credit inquiries. A 'yes' blocks the credit path (lender payment may still work) — record it exactly, never negotiate around it on the call."),
            ("What is the approved credit limit process — is there a starting limit, and how does it grow?",
             "Unknown limit is not unlimited. Record only confirmed figures."),
            ("Do you provide reseller / government / institutional pricing, and can we get a catalog or price file (Excel/CSV)?",
             "Pricing files feed catalog pricing research. Ask for the file format and how often it updates; record the source and date when received."),
            ("Which manufacturers and product categories do you represent? Any authorization requirements for government sales?",
             "Manufacturer authorization decides which contracts we can bid. Record per manufacturer when known."),
            ("Can you drop-ship (blind/unbranded) directly to our customer? Freight thresholds, liftgate/inside delivery, lead times, backorder and return policies?",
             "Fulfillment capability can disqualify an otherwise good price. Record on the supplier's fulfillment fields."),
            ("If we can't qualify for credit yet, what would need to change — and would you accept direct payment from a purchase-order lender?",
             "New-business exceptions and lender-pay acceptance keep contracts executable. Record the exact milestone for future follow-up."),
        ],
        "close": (
            "\"Thank you — I'll send over our W-9 and resale certificate if useful. "
            "What's the best email for the application, and when should I follow up?\""
        ),
    },
    {
        "key": "purchase_order_financing",
        "title": "Purchase order financing",
        "purpose": (
            "PO financing pays our supplier so we can fulfill a contract before the "
            "buyer pays us. The numbers that decide everything are the FUNDING "
            "amount (what fulfillment costs), not the contract's revenue."
        ),
        "opening": (
            "\"Hi, I'm Sam with M3 Supply LLC, a product reseller bidding on government "
            "and institutional purchase orders. We use purchase order financing to fund "
            "supplier costs. I'd like to understand your program's requirements — "
            "including whether a newer business like ours can qualify.\""
        ),
        "questions": [
            ("Do you work with newer businesses / startups? Minimum time in business and annual revenue?",
             "Records go in the program's qualification fields. If we don't qualify today, capture the exact milestone — that company becomes a future option, never a rejection to delete."),
            ("What are your minimum and maximum FUNDING amounts — and separately, minimum and maximum CONTRACT values?",
             "These are different figures and both are mandatory fields. A $100k contract needing $80k of funding fails a $100k funding minimum."),
            ("What percentage of fulfillment costs do you fund? What fees — origination, monthly, minimums — and maximum duration?",
             "Fees decide real profitability. Record the structure, not a marketing 'starting rate' as if it were our rate."),
            ("Is a personal guarantee, personal credit inquiry, or owner cash contribution required?",
             "Any 'yes' conflicts with current M3 policy and marks the program incompatible for now. Ask neutrally; record exactly."),
            ("Do you pay the supplier directly? Must suppliers be pre-approved or domestic? Can you combine with supplier Net-30 terms?",
             "Determines which suppliers the program can work with — record under supplier payment requirements."),
            ("Can you finance multiple contracts at the same time? Maximum combined exposure?",
             "Growth depends on simultaneous capacity. Record the combined cap, never assume it."),
            ("What documents do you need from us, and how fast is approval once we have a purchase order?",
             "Feeds our application checklist and deadline planning."),
        ],
        "close": (
            "\"Thanks — I'll record your requirements on our side. If we bring you a "
            "specific purchase order, who is the right contact and what should the "
            "first package include?\""
        ),
    },
    {
        "key": "government_contract_financing",
        "title": "Government contract financing",
        "purpose": (
            "Government buyers pay reliably but slowly, and assignment-of-proceeds "
            "rules decide who the buyer may pay. This conversation confirms which "
            "buyer types qualify and how proceeds are assigned."
        ),
        "opening": (
            "\"Hi, I'm Sam with M3 Supply LLC. We resell products to federal, state, "
            "local, and school buyers, and I'm confirming which of those contract "
            "types your programs support and how assignment of proceeds works.\""
        ),
        "questions": [
            ("Which buyers qualify — federal, state, local, school districts, universities, utilities, cooperatives?",
             "Record eligible buyer types on the program; a federal-only lender can't fund a school contract."),
            ("How does assignment of proceeds work with your program? Any buyer forms or notices required?",
             "Assignment decides whether the lender can be paid by the buyer directly — record the process."),
            ("Is funding available before fulfillment (to pay the supplier), or only after delivery/invoice?",
             "Pre-delivery funding is the difference between executable and theoretical. Record plainly."),
            ("Are there buyer or contract types you exclude — contract vehicles, BPAs, multi-year agreements?",
             "Exclusions recorded now prevent wasted applications later."),
            ("For a specific awarded contract, what would transaction approval require and how long does it take?",
             "Distinguishes preliminary discussion from transaction approval — never record a chat as an approval."),
        ],
        "close": (
            "\"I'll keep your requirements on file. When we have an awarded contract "
            "that fits, I'll reach out with the purchase order and supplier details.\""
        ),
    },
    {
        "key": "invoice_factoring",
        "title": "Invoice financing & factoring",
        "purpose": (
            "Factoring funds money AFTER we invoice — it cannot pay a supplier "
            "before delivery. It can still shorten our cash cycle after shipment, "
            "sometimes alongside PO financing."
        ),
        "opening": (
            "\"Hi, I'm Sam with M3 Supply LLC, a product reseller to government and "
            "institutional buyers. I'm confirming how your invoice financing works — "
            "timing, advance rates, and fees — for after we've delivered and invoiced.\""
        ),
        "questions": [
            ("When exactly does funding become available — invoice submission, buyer acceptance, or later?",
             "Timing decides the cash gap we still carry. Record the trigger event."),
            ("What advance percentage do you fund, and what reserve do you hold back until the buyer pays?",
             "Advance minus reserve is what actually reaches us — record both."),
            ("Is it recourse or non-recourse? What happens if a buyer pays late?",
             "Recourse means the risk comes back to M3. Record which, and late-payment costs."),
            ("Full fee picture: discount rate, monthly minimums, wire/ACH fees, early/late fees?",
             "Real financing cost feeds profitability math; a headline rate alone is not usable."),
            ("Can factoring be combined with purchase order financing or supplier credit on the same contract?",
             "Combined structures may make a contract executable — record whether allowed."),
            ("Minimum invoice amounts and any buyer concentration limits?",
             "Small school invoices may fall below minimums — record them separately from contract minimums."),
        ],
        "close": (
            "\"Thanks — I'll note your terms. When we have delivered orders invoiced, "
            "I'll confirm eligibility invoice-by-invoice before counting on funding.\""
        ),
    },
]


def get_guides() -> list[dict]:
    return GUIDES
