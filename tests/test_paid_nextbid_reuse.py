"""Already-paid NextBid bodies must feed free funnel checks without re-buying."""

from m3.research.nextbid_response_store import _opportunity_from_paid_body


def test_opportunity_from_paid_body_nested():
    body = {"ok": True, "opportunity": {"nb_id": "NB1", "solicitation_number": "ABC-1"}}
    opp = _opportunity_from_paid_body(body)
    assert opp is not None
    assert opp["solicitation_number"] == "ABC-1"


def test_opportunity_from_paid_body_flat():
    body = {"nb_id": "NB2", "solicitation_number": "XYZ-9", "title": "Widgets"}
    opp = _opportunity_from_paid_body(body)
    assert opp is not None
    assert opp["nb_id"] == "NB2"
