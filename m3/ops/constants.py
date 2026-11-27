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

TASK_CATEGORIES: list[tuple[str, str]] = [
    ("initial_call", "Initial supplier call"),
    ("follow_up", "Supplier follow-up"),
    ("credit_application", "Credit application"),
    ("reconsideration", "Application reconsideration"),
    ("request_catalog", "Request product catalog"),
    ("request_pricing", "Request pricing"),
    ("confirm_terms", "Confirm account terms"),
    ("verify_shipping", "Verify shipping"),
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
    ("note", "Internal note"),
]

YN_UNKNOWN: list[tuple[str, str]] = [
    ("unknown", "Unknown"),
    ("yes", "Yes"),
    ("no", "No"),
]

# Seeded once into supplier_categories — editable in UI afterward.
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
