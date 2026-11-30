"""Sam Operations constants — statuses and categories (UI-editable categories live in DB)."""

from __future__ import annotations

APPLICATION_STATUSES: list[tuple[str, str]] = [
    ("not_contacted", "Not Contacted"),
    ("contacted", "Contacted"),
    ("application_requested", "Application Requested"),
    ("application_started", "Application Started"),
    ("application_submitted", "Application Submitted"),
    ("awaiting_response", "Awaiting Response"),
    ("additional_info_required", "Additional Information Required"),
    ("approved", "Approved"),
    ("denied", "Denied"),
    ("reconsideration_requested", "Reconsideration Requested"),
    ("inactive", "Inactive"),
]

ORG_KINDS: list[tuple[str, str]] = [
    ("supplier", "Supplier"),
    ("financing", "Financing provider"),
    ("both", "Both supplier and financing"),
]

VERIFICATION_STATUSES: list[tuple[str, str]] = [
    ("unverified", "Unverified"),
    ("reported_verbally", "Reported verbally"),
    ("confirmed_email", "Confirmed by email"),
    ("confirmed_written", "Confirmed by written terms"),
    ("approved_for_m3", "Approved for M3"),
    ("declined", "Declined"),
    ("expired", "Expired"),
]

TASK_CATEGORIES: list[tuple[str, str]] = [
    ("initial_call", "Initial supplier call"),
    ("follow_up", "Supplier follow-up"),
    ("credit_application", "Credit application"),
    ("reconsideration", "Application reconsideration"),
    ("request_catalog", "Request product catalog"),
    ("request_pricing", "Request pricing"),
    ("confirm_terms", "Confirm account terms"),
    ("verify_shipping", "Verify shipping"),
    ("financing_call", "Financing company call"),
    ("financing_application", "Financing application"),
    ("other", "Other"),
]

ACTIVITY_TYPES: list[tuple[str, str]] = [
    ("call", "Call"),
    ("email", "Email"),
    ("application", "Application"),
    ("follow_up", "Follow-up"),
    ("response", "Response"),
    ("pricing", "Pricing discussion"),
    ("account", "Account approval/denial"),
    ("financing", "Financing discussion"),
    ("quote", "Quote"),
    ("document", "Document received"),
    ("note", "Internal note"),
]

YN_UNKNOWN: list[tuple[str, str]] = [
    ("unknown", "Unknown"),
    ("yes", "Yes"),
    ("no", "No"),
]

FINANCING_TYPES: list[tuple[str, str]] = [
    ("po_financing", "Purchase order financing"),
    ("invoice_factoring", "Invoice factoring"),
    ("ar_financing", "Accounts receivable financing"),
    ("gov_contract_financing", "Government contract financing"),
    ("combined", "Combined financing arrangement"),
    ("other", "Other / unknown"),
]

ARRANGEMENT_OWNER_DECISIONS: list[tuple[str, str]] = [
    ("pending", "Pending owner review"),
    ("proposed", "Proposed by Sam"),
    ("approved_for_use", "Approved for use"),
    ("rejected", "Rejected"),
    ("withdrawn", "Withdrawn"),
]

DEFAULT_SUPPLIER_CATEGORIES: list[tuple[str, str]] = [
    ("Appliances", "appliances"),
    ("Janitorial supplies", "janitorial_supplies"),
    ("Floor scrubbers", "floor_scrubbers"),
    ("Tools and MRO", "tools_mro"),
    ("Carts and utility vehicles", "carts_utility_vehicles"),
    ("School and parks equipment", "school_parks_equipment"),
    ("Office supplies", "office_supplies"),
    ("Medical supplies", "medical_supplies"),
    ("Other physical products", "other_physical_products"),
]

DOC_CHECKLIST_KEYS: list[tuple[str, str]] = [
    ("w9_requested", "W-9 requested"),
    ("w9_supplied", "W-9 supplied"),
    ("resale_cert_requested", "Resale certificate requested"),
    ("resale_cert_supplied", "Resale certificate supplied"),
    ("ein_requested", "EIN / tax ID requested"),
    ("ein_supplied", "EIN / tax ID supplied"),
    ("duns_requested", "D-U-N-S requested"),
    ("duns_supplied", "D-U-N-S supplied"),
    ("sales_tax_requested", "Sales tax registration requested"),
    ("sales_tax_supplied", "Sales tax registration supplied"),
]

FINANCING_QUESTIONS: list[tuple[str, str]] = [
    ("startup_ok", "Can a new LLC / startup qualify?"),
    ("federal_ok", "Federal contracts accepted?"),
    ("state_ok", "State contracts accepted?"),
    ("local_ok", "Local contracts accepted?"),
    ("min_financing", "Minimum financing amount?"),
    ("max_financing", "Maximum financing amount?"),
    ("min_margin", "Minimum gross margin?"),
    ("min_revenue", "Minimum annual revenue?"),
    ("tib", "Time-in-business requirement?"),
    ("min_contracts", "Minimum completed contracts?"),
    ("pg_required", "Personal guarantee required?"),
    ("personal_credit", "Personal credit pull required?"),
    ("personal_indemnity", "Personal indemnity required?"),
    ("cash_collateral", "Cash collateral from owner required?"),
    ("upfront_fees", "Upfront / application fees?"),
    ("direct_supplier_pay", "Direct supplier payment supported?"),
    ("freight_funding", "Can fund freight?"),
    ("pre_delivery", "Can fund before delivery / invoice?"),
    ("factoring_compat", "Compatible with invoice factoring?"),
    ("po_to_factor", "PO-to-factoring conversion supported?"),
    ("funding_timeline", "Typical funding timeline?"),
    ("recourse", "Recourse / nonpayment liability?"),
    ("future_milestones", "What would M3 need later to qualify?"),
]

SUPPLIER_QUESTIONS: list[tuple[str, str]] = [
    ("catalog", "Products / catalog available?"),
    ("gov_pricing", "Government / reseller pricing?"),
    ("min_open", "Minimum opening order?"),
    ("min_ongoing", "Minimum ongoing orders?"),
    ("net_terms", "Net terms offered?"),
    ("credit_limit", "Credit limit (if confirmed)?"),
    ("trade_refs", "Trade references required?"),
    ("new_biz_exception", "New-business exceptions available?"),
    ("pg_required", "Personal guarantee required?"),
    ("personal_credit", "Personal credit check required?"),
    ("lender_pay", "Accepts direct payment from a PO lender?"),
    ("dropship", "Drop-shipping available?"),
    ("blind_ship", "Blind / unmarked shipping?"),
    ("delivery_areas", "Delivery coverage?"),
    ("lead_times", "Typical lead times?"),
    ("freight", "Freight arrangements?"),
    ("returns", "Returns / restocking?"),
    ("po_accept", "Accepts government purchase orders?"),
    ("gpc", "GPC / credit card acceptance?"),
]

# Starter financing orgs — not approvals. Unknown stays unknown.
SEED_FINANCING_ORGS: list[dict] = [
    {
        "name": "SouthStar Capital",
        "website": "https://southstarcapital.com",
        "organization_kind": "financing",
        "company_description": "Government contract / PO financing and related facilities (verify current programs).",
        "programs": [
            {
                "name": "Government contract / PO financing",
                "financing_type": "gov_contract_financing",
                "description": "Starter record — verify startup eligibility, minimums, margins, PG requirements.",
                "terms": {
                    "startup_companies_accepted": "unknown",
                    "personal_guarantee_required": "unknown",
                    "personal_credit_check_required": "unknown",
                    "personal_indemnity_required": "unknown",
                    "upfront_owner_cash_required": "unknown",
                    "direct_supplier_payment_supported": "unknown",
                    "minimum_financing_amount": None,
                    "maximum_financing_amount": None,
                    "minimum_gross_margin_pct": None,
                    "m3_application_approved": "unknown",
                },
            },
            {
                "name": "Invoice factoring",
                "financing_type": "invoice_factoring",
                "description": "May fund after eligible invoice — not pre-delivery supplier cost by itself.",
                "terms": {
                    "startup_companies_accepted": "unknown",
                    "personal_guarantee_required": "unknown",
                    "personal_credit_check_required": "unknown",
                    "direct_supplier_payment_supported": "no",
                    "m3_application_approved": "unknown",
                },
            },
        ],
    },
    {
        "name": "TradeCap Partners",
        "website": "https://tradecappartners.com",
        "organization_kind": "financing",
        "company_description": "Distributor/reseller PO financing focus — verify direct supplier pay, freight, minimums.",
        "programs": [
            {
                "name": "PO financing for resellers",
                "financing_type": "po_financing",
                "terms": {
                    "startup_companies_accepted": "unknown",
                    "personal_guarantee_required": "unknown",
                    "personal_credit_check_required": "unknown",
                    "direct_supplier_payment_supported": "unknown",
                    "m3_application_approved": "unknown",
                },
            }
        ],
    },
    {
        "name": "Riviera Finance",
        "website": "https://rivierafinance.com",
        "organization_kind": "financing",
        "company_description": "Invoice factoring / government receivables focus — verify advance rates and recourse.",
        "programs": [
            {
                "name": "Invoice factoring",
                "financing_type": "invoice_factoring",
                "terms": {
                    "startup_companies_accepted": "unknown",
                    "personal_guarantee_required": "unknown",
                    "personal_credit_check_required": "unknown",
                    "direct_supplier_payment_supported": "no",
                    "m3_application_approved": "unknown",
                },
            }
        ],
    },
    {
        "name": "SMB Compass",
        "website": "https://smbcompass.com",
        "organization_kind": "financing",
        "company_description": "Verify actual underwriting partner requirements, minimums, and PG rules.",
        "programs": [
            {
                "name": "Primary financing program (verify partner)",
                "financing_type": "other",
                "terms": {
                    "startup_companies_accepted": "unknown",
                    "personal_guarantee_required": "unknown",
                    "personal_credit_check_required": "unknown",
                    "m3_application_approved": "unknown",
                },
            }
        ],
    },
    {
        "name": "King Trade Capital",
        "website": "https://kingtradecapital.com",
        "organization_kind": "financing",
        "company_description": "Potential future relationship — confirm qualification thresholds before marking M3 eligible.",
        "programs": [
            {
                "name": "Trade / PO financing (future option)",
                "financing_type": "po_financing",
                "terms": {
                    "startup_companies_accepted": "unknown",
                    "personal_guarantee_required": "unknown",
                    "personal_credit_check_required": "unknown",
                    "m3_application_approved": "unknown",
                },
                "relationship": {"contact_status": "not_contacted", "future_option": True},
            }
        ],
    },
]
