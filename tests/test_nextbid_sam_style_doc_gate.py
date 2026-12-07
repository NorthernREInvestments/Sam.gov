"""NextBid attachment spend must probe free links first (SAM-style)."""

from __future__ import annotations

from unittest.mock import patch

from m3.research.document_fetch_plan import (
    build_document_fetch_plan,
    sam_style_attachment_class,
)
from m3.research.nextbid_acquire import maybe_nextbid_documents, try_original_gov_documents


def test_sam_style_rejects_link_type_for_paid():
    cls = sam_style_attachment_class(
        {"type": "link", "url": "https://portal.example/bid/1", "name": "Portal"}
    )
    assert cls["downloadable_paid"] is False
    assert cls["class"] == "external_link"


def test_plan_blocks_paid_until_free_exhausted():
    entries = [
        {
            "name": "Spec.pdf",
            "sha256": "abc123def456",
            "source_url": "https://agency.example/files/spec.pdf",
        },
        {"type": "link", "name": "Portal", "url": "https://portal.example/x"},
        {"kind": "document0", "path": "document0/out.json"},
    ]
    blocked = build_document_fetch_plan(
        nb_id="nb1", entries=entries, free_urls_exhausted=False
    )
    assert blocked["paid_download_blocked_until_free_exhausted"] is True
    assert blocked["targets_for_download"] == []
    assert any("document0" in str(x.get("reason")) for x in blocked["do_not_spend_credits_on"])

    open_paid = build_document_fetch_plan(
        nb_id="nb1", entries=entries, free_urls_exhausted=True, max_paid_credits=2
    )
    assert len(open_paid["targets_for_download"]) == 1
    assert open_paid["targets_for_download"][0]["sha256"].startswith("abc123")


def test_try_original_gov_probes_before_fetch():
    item = {
        "attachment_candidates": [
            {"url": "https://agency.example/files/a.pdf"},
            {"url": "https://portal.example/login"},
        ]
    }

    def _probe(url, timeout=8):
        if url.endswith(".pdf"):
            return {
                "ok": True,
                "downloadable": True,
                "status": 200,
                "reason": "probe_ok_file",
                "content_type": "application/pdf",
            }
        return {
            "ok": False,
            "downloadable": False,
            "status": 200,
            "reason": "html_page_not_file",
            "content_type": "text/html",
        }

    with patch("m3.research.nextbid_acquire.probe_public_url", side_effect=_probe), patch(
        "m3.research.nextbid_acquire.fetch_bytes",
        return_value=(200, "https://agency.example/files/a.pdf", b"%PDF-1.4" + b"x" * 500, "application/pdf"),
    ), patch(
        "m3.research.nextbid_acquire.fetch_text",
        return_value=(200, "https://portal.example/login", "<html>sign in</html>"),
    ):
        out = try_original_gov_documents(item)

    assert out["gov_doc_attempted"] is True
    assert out["gov_free_urls_exhausted"] is True
    assert len(out.get("gov_downloaded") or []) == 1
    assert out["gov_downloaded"][0]["via"] == "probed_file"
    assert any(
        x.get("reason") == "html_page_not_file" for x in (out.get("gov_doc_skipped_links") or [])
    )


def test_maybe_nextbid_docs_runs_free_before_list():
    class _Budget:
        def can_spend(self, *_a, **_k):
            return True

    class _Client:
        budget = _Budget()

        def list_documents(self, nb_id):
            raise AssertionError("list_documents must not run when gov docs already sufficient")

    item = {
        "nb_id": "nb-1",
        "gov_doc_attempted": True,
        "gov_downloaded": [{"url": "https://x/a.pdf", "bytes": 1000}],
        "document_text": "x" * 500,
    }
    out = maybe_nextbid_documents(_Client(), item)
    assert out["nextbid_docs_skipped"] == "gov_docs_sufficient"
