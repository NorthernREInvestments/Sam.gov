"""Free SAM list classify stamps link_only vs has_pending_files without PDF."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from m3.research.auto_pipeline import stamp_doc_capture_from_inventory
from m3.research.sam_documents import inventory_from_resources


def test_inventory_link_only_vs_files():
    inv_links = inventory_from_resources(
        [
            {
                "type": "link",
                "uri": "https://neco.navy.mil/portal/doc",
                "resourceId": "L1",
            }
        ],
        notice_id="N1",
    )
    assert inv_links["link_only"] is True
    assert inv_links["has_pending_files"] is False

    inv_files = inventory_from_resources(
        [
            {
                "type": "file",
                "resourceId": "F1",
                "name": "spec.pdf",
                "uri": "https://sam.gov/file/F1",
            }
        ],
        notice_id="N2",
    )
    # downloadable classification depends on policy; at least files or other present
    assert isinstance(inv_files.get("files"), list)


def test_stamp_link_only_does_not_mark_portal_researched():
    opp = SimpleNamespace(raw_evidence={})
    inv = {
        "ok": True,
        "link_only": True,
        "has_pending_files": False,
        "external_links": [
            {"url": "https://neco.navy.mil/x", "portal": "neco.navy.mil"}
        ],
        "from_cache": True,
    }
    out = stamp_doc_capture_from_inventory(opp, inv)
    assert out["kind"] == "links"
    cap = opp.raw_evidence["doc_capture"]
    assert cap["link_only"] is True
    assert cap.get("status") != "researched_external_portal"
    assert cap["external_attachment_links"]


def test_stamp_files_queues_retrieval():
    opp = SimpleNamespace(raw_evidence={})
    inv = {
        "ok": True,
        "link_only": False,
        "has_pending_files": True,
        "pending_files": [{"resource_id": "F1"}],
        "files": [{"resource_id": "F1"}],
        "from_cache": False,
    }
    out = stamp_doc_capture_from_inventory(opp, inv)
    assert out["kind"] == "files"
    cap = opp.raw_evidence["doc_capture"]
    assert cap["has_pending_files"] is True
    assert cap["status"] == "queued_retrieval_pending"
