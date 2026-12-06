"""SAM download classification — link vs file vs access-restricted."""

from __future__ import annotations


def test_classify_link_not_downloadable():
    from m3.research.sam_download_policy import classify_attachment

    out = classify_attachment(
        {
            "type": "link",
            "size": 0,
            "resourceId": "abc",
            "uri": "https://piee.eb.mil/foo",
        }
    )
    assert out["downloadable"] is False
    assert out["class"] == "external_link"


def test_classify_public_file_downloadable():
    from m3.research.sam_download_policy import classify_attachment

    out = classify_attachment(
        {
            "type": "file",
            "size": 12000,
            "resourceId": "abc123",
            "accessStatus": "public",
            "name": "SOW.pdf",
        }
    )
    assert out["downloadable"] is True
    assert out["class"] == "file"


def test_http_400_link_message():
    from m3.research.sam_download_policy import classify_http_failure

    body = b'{"errors":{"message":"Download not available for links"}}'
    out = classify_http_failure(status_code=400, body=body)
    assert out["reason"] == "link_not_downloadable"
    assert out["permanent_resource"] is True
    assert out["correctable_auth"] is False


def test_http_401_access_restricted_correctable():
    from m3.research.sam_download_policy import classify_http_failure

    body = b'{"errors":{"message":"User is not authorized to download the attachment."}}'
    out = classify_http_failure(status_code=401, body=body)
    assert out["reason"] == "access_restricted"
    assert out["correctable_auth"] is True
    assert out["permanent_resource"] is False
