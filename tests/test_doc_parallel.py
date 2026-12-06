"""Bounded doc-capture worker knobs (no live SAM / OpenAI)."""

from m3.research.auto_pipeline import doc_capture_worker_count


def test_doc_workers_default_ninety_six(monkeypatch):
    monkeypatch.delenv("M3_DOC_CAPTURE_WORKERS", raising=False)
    assert doc_capture_worker_count() == 96


def test_doc_workers_cap_at_two_fifty_six(monkeypatch):
    monkeypatch.setenv("M3_DOC_CAPTURE_WORKERS", "999")
    assert doc_capture_worker_count() == 256


def test_doc_workers_floor_at_one(monkeypatch):
    monkeypatch.setenv("M3_DOC_CAPTURE_WORKERS", "0")
    assert doc_capture_worker_count() == 1
