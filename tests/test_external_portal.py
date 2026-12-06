from m3.research.external_portal import (
    extract_neco_additional_document_index_urls,
    extract_neco_attachment_file_urls,
    extract_portal_attachment_file_urls,
    extract_portal_attachment_index_urls,
    neco_url_from_solicitation,
    parse_neco_html,
    portal_html_missing_additional_docs,
)


SAMPLE = """
<html><body>
<span id="soln_text">N00104-27-Q-TA23-N0010427QTA23</span>
<td>Quote to be Received By:</td><td>Mon, Dec 07, 2026 04:30 pm Eastern Time</td>
<td>FOB Point</td><td>Origin (Shipping Point)</td>
<td>Shipment Payment</td><td>Paid by Buyer</td>
<td>National Stock Number</td><td>4820-01-217-9995</td>
<td>Nomenclature</td><td>VALVE, REGULATING, FL</td>
<td>Quantity:</td><td>&nbsp;5&nbsp;&nbsp;&nbsp;Each</td>
<td>Contract Type:</td><td>Firm Fixed Price</td>
<a href="/biz_ops/necoattach.aspx?soln13=N0010427QTA23">Click here for Additional Documents</a>
</body></html>
"""

ATTACH_PAGE = """
<html><body>
<table><tr><td class="tbl_hdr">Attached Files</td></tr>
<tr><td><a href='/necoattach/N0010427QTA23.pdf'>N0010427QTA23.pdf</a></td></tr>
</table>
</body></html>
"""


def test_parse_neco_quantity_and_nsn():
    parsed = parse_neco_html(SAMPLE, source_url="https://www.neco.navy.mil/x")
    assert parsed["quantity"] == 5.0
    assert parsed["unit_of_measure"] == "EA"
    assert parsed["nsn"] == "4820012179995"
    assert "VALVE" in (parsed.get("nomenclature") or "").upper()
    assert parsed.get("additional_documents_index_urls")


def test_neco_additional_documents_links():
    idxs = extract_neco_additional_document_index_urls(
        SAMPLE, page_url="https://www.neco.navy.mil/biz_ops/840-v5soln.aspx?soln=N0010427QTA23"
    )
    assert idxs and "necoattach.aspx" in idxs[0]
    files = extract_neco_attachment_file_urls(
        ATTACH_PAGE, page_url="https://www.neco.navy.mil/biz_ops/necoattach.aspx?soln13=N0010427QTA23"
    )
    assert len(files) == 1
    assert files[0]["name"] == "N0010427QTA23.pdf"
    assert files[0]["url"].endswith("/necoattach/N0010427QTA23.pdf")


def test_neco_url_from_navy_sol():
    url = neco_url_from_solicitation("N0010427QTA23")
    assert url and "N0010427QTA23" in url
    assert neco_url_from_solicitation("SPRTA1-27-R-0030") is None


def test_portal_html_missing_additional_docs_detects_legacy():
    legacy = {
        "status": "researched_external_portal_html",
        "downloaded_count": 0,
        "additional_documents": None,
        "external_portal_research": {
            "source": "neco_portal_html",
            "source_url": "https://www.neco.navy.mil/biz_ops/840-v5.aspx?sol=N0010427QTA23",
            "note": "Public portal HTML — no SAM Opportunities API credits used.",
        },
    }
    assert portal_html_missing_additional_docs(legacy) is True
    # Non-NECO portal HTML also owes an attachments pass.
    generic = {
        "status": "researched_external_portal_html",
        "downloaded_count": 0,
        "additional_documents": None,
        "external_portal_research": {
            "ok": True,
            "source": "external_portal_html",
            "source_url": "https://procurement.example.gov/opp/123",
            "note": "Public portal HTML — no SAM Opportunities API credits used.",
        },
    }
    assert portal_html_missing_additional_docs(generic) is True
    legacy_done = {
        **legacy,
        "additional_documents": {"index_urls": [], "downloaded_count": 0, "identified_count": 0},
    }
    assert portal_html_missing_additional_docs(legacy_done) is False


def test_additional_documents_anchor_text_match():
    html = (
        '<a href="/biz_ops/necoattach.aspx?soln13=N0010427QTA23">'
        "Click here for Additional Documents</a>"
    )
    idxs = extract_neco_additional_document_index_urls(
        html, page_url="https://www.neco.navy.mil/biz_ops/840-v5.aspx?sol=N0010427QTA23"
    )
    assert idxs and "necoattach.aspx" in idxs[0]


def test_generic_portal_attachment_links_same_host():
    html = """
    <html><body>
      <a href="/docs/view_attachments.aspx?id=99">View Documents</a>
      <a href="/files/RFQ-123.pdf">RFQ-123.pdf</a>
      <a href="https://evil.example/ads/spam.pdf">spam</a>
    </body></html>
    """
    base = "https://procurement.example.gov/opp/123"
    idxs = extract_portal_attachment_index_urls(html, page_url=base)
    assert idxs and "view_attachments.aspx" in idxs[0]
    files = extract_portal_attachment_file_urls(html, page_url=base)
    assert len(files) == 1
    assert files[0]["name"] == "RFQ-123.pdf"
    assert "procurement.example.gov" in files[0]["url"]
