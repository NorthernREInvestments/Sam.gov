from m3.research.sam_documents import (
    external_links_from_stored_item,
    inventory_from_resources,
)
from m3.research.sam_download_policy import classify_attachment, classify_http_failure


def test_429_is_only_api_limit_class():
    c = classify_http_failure(status_code=429, body=b'{"message":"Too Many Requests"}')
    assert c["counts_as_api_limit"] is True
    assert c["http_class"] == "rate_limit"
    assert c["reason"] == "rate_limited"


def test_401_403_not_api_limit():
    a = classify_http_failure(status_code=401, body=b'{"errors":{"message":"User is not authorized"}}')
    assert a["counts_as_api_limit"] is False
    assert a["http_class"] == "unauthorized"
    b = classify_http_failure(status_code=403, body=b"forbidden")
    assert b["counts_as_api_limit"] is False
    assert b["http_class"] == "forbidden"


def test_400_link_and_404_and_5xx_not_api_limit():
    link = classify_http_failure(
        status_code=400, body=b'{"errors":{"message":"Download not available for links"}}'
    )
    assert link["counts_as_api_limit"] is False
    assert link["reason"] == "link_not_downloadable"
    nf = classify_http_failure(status_code=404)
    assert nf["counts_as_api_limit"] is False
    srv = classify_http_failure(status_code=503)
    assert srv["counts_as_api_limit"] is False
    assert srv["http_class"] == "server_error"


def test_link_attachment_not_downloadable():
    cls = classify_attachment({"type": "link", "uri": "https://www.neco.navy.mil/x", "resourceId": "abc"})
    assert cls["downloadable"] is False
    assert cls["class"] == "external_link"


def test_inventory_link_only_from_stored_resources():
    inv = inventory_from_resources(
        [
            {
                "type": "link",
                "uri": "https://www.dibbs.bsm.dla.mil/rfq/rfqrec.aspx?sn=SPE7M227T1055",
                "resourceId": "abc",
                "size": 0,
            }
        ]
    )
    assert inv["link_only"] is True
    assert inv["has_pending_files"] is False
    assert inv["external_links"][0]["url"].startswith("https://www.dibbs")


def test_stored_item_links_skip_sam_file_urls():
    links = external_links_from_stored_item(
        {
            "document_urls": [
                "https://www.neco.navy.mil/biz_ops/840-v5soln.aspx?soln=N001",
                "https://sam.gov/api/prod/opps/v3/opportunities/resources/files/abc/download",
            ],
            "external_attachment_links": [
                {"url": "https://www.dibbs.bsm.dla.mil/rfq/rfqrec.aspx?sn=SPE1", "portal": "www.dibbs.bsm.dla.mil"}
            ],
        }
    )
    urls = {l["url"] for l in links}
    assert "https://www.neco.navy.mil/biz_ops/840-v5soln.aspx?soln=N001" in urls
    assert "https://www.dibbs.bsm.dla.mil/rfq/rfqrec.aspx?sn=SPE1" in urls
    assert not any("sam.gov" in u for u in urls)
