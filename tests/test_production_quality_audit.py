"""Production quality audit catch+fix (free path)."""

from __future__ import annotations

from m3.research.production_quality_audit import _opp_needs_field_scrub, _scrub_opportunity_fields


class _FakeOpp:
    def __init__(self, **kwargs):
        self.id = kwargs.get("id", "opp-1")
        self.title = kwargs.get("title", "VERTICAL BLINDS")
        self.deadline_at = kwargs.get("deadline_at")
        self.geo_state = kwargs.get("geo_state", "NY")
        self.quantity = kwargs.get("quantity", "43")
        self.set_aside = None
        self.set_aside_verified = False
        self.solicitation_number = "260237-002"
        self.buyer_name = "Erie County"
        self.product_category = "facilities"
        self.official_url = "https://example.gov/bid"
        self.documents_available = "yes"
        self.estimated_value_min = None
        self.estimated_value_max = None
        self.estimated_value_unknown = True
        self.raw_evidence = kwargs.get("raw_evidence") or {}


class _FakeDb:
    def add(self, _obj):
        return None


def test_needs_scrub_when_deadline_present_but_reason_stale():
    from datetime import datetime, timezone

    o = _FakeOpp(
        deadline_at=datetime(2026, 12, 11, tzinfo=timezone.utc),
        raw_evidence={
            "unavailable_reasons": {
                "deadline_at": "Closing date/time was not present on the listing fields M3 retrieved.",
                "geo_city": "City not published on the retrieved listing.",
            },
            "field_status": {"deadline_at": "not_published", "geo_city": "not_published"},
            "dual_pass": {
                "shipping_delivery": {
                    "destination": "95 Franklin St, 13th Floor, Buffalo, NY 14202",
                }
            },
        },
    )
    assert _opp_needs_field_scrub(o) is True
    fix = _scrub_opportunity_fields(_FakeDb(), o)
    assert fix is not None
    assert "deadline_at" in fix["removed_reasons"]
    assert fix["geo_city"] == "Buffalo"
    assert "deadline_at" not in (o.raw_evidence.get("unavailable_reasons") or {})
    assert "geo_city" not in (o.raw_evidence.get("unavailable_reasons") or {})


def test_no_scrub_when_clean():
    from datetime import datetime, timezone

    o = _FakeOpp(
        deadline_at=datetime(2026, 12, 11, tzinfo=timezone.utc),
        raw_evidence={
            "geo_city": "Buffalo",
            "unavailable_reasons": {
                "set_aside": "Set-aside not published on the retrieved listing.",
            },
            "field_status": {"deadline_at": "verified", "geo_city": "verified"},
            "dual_pass": {
                "shipping_delivery": {
                    "destination": "95 Franklin St, 13th Floor, Buffalo, NY 14202",
                }
            },
        },
    )
    assert _opp_needs_field_scrub(o) is False
