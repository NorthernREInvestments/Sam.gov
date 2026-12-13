"""Selected checkbox / SF-18 marks — not FAR menus or form titles."""

from m3.research.extract_fields import extract_set_aside_decision


def test_sf18_is_not_beats_small_business_phrase():
    text = "THIS RFQ _ IS x IS NOT A SMALL BUSINESS SET-ASIDE. Furnish spare parts."
    d = extract_set_aside_decision(text)
    assert d["status"] == "unrestricted"
    assert d["set_aside"] == "unrestricted"


def test_sf18_is_set_aside_selected():
    text = "THIS RFQ x IS _ IS NOT A SMALL BUSINESS SET-ASIDE."
    d = extract_set_aside_decision(text)
    assert d["status"] == "small_business"
    assert "SMALL BUSINESS" in d["set_aside"].upper()


def test_wosb_form_title_ignored_when_unrestricted_checkbox_yes():
    text = (
        "WOMEN-OWNED SMALL BUSINESS (WOSB) SOLICITATION/CONTRACT/ORDER FOR COMMERCIAL "
        "PRODUCTS AND COMMERCIAL SERVICES\n"
        "10unrestrictedcheckbox: Yes\n"
        "10smallbusinesscheckbox: Off\n"
        "10wosbcheckbox: Off\n"
    )
    d = extract_set_aside_decision(text)
    assert d["status"] == "unrestricted"
    assert d["source"] == "sf1449_acquisition_unrestricted"


def test_far_52_219_menu_is_not_set_aside():
    text = (
        "52.219-1 Small Business Program Representations. The offeror represents as "
        "part of its offer that it is a women-owned small business concern."
    )
    d = extract_set_aside_decision(text)
    assert d["status"] in {"unknown", "insufficient_selection_evidence"} or d.get("set_aside") in {
        None,
        "",
    }


def test_checked_small_business_checkbox_yes():
    text = "10unrestrictedcheckbox: Off\n10smallbusinesscheckbox: Yes\n10wosbcheckbox: Off\n"
    d = extract_set_aside_decision(text)
    assert d["status"] == "program"
    assert "SMALL BUSINESS" in d["set_aside"].upper()
