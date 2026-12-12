"""Back-compat shim — underwriting is the owner numbers surface."""

from m3.research.underwriting import (  # noqa: F401
    FINANCE_KEY,
    build_finance_review_package,
    build_underwriting_package,
    build_underwriting_summary,
    get_opportunity,
    list_finance_review_queue,
    list_underwriting_queue,
    owner_finance_decision,
    owner_underwriting_decision,
)
