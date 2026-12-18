"""Bounded doc-capture worker knobs (no live SAM / OpenAI)."""

from m3.research.auto_pipeline import doc_capture_worker_count, sam_files_worker_count


def test_doc_workers_default_twenty_four(monkeypatch):
    monkeypatch.delenv("M3_DOC_CAPTURE_WORKERS", raising=False)
    assert doc_capture_worker_count() == 24


def test_doc_workers_cap_at_sixty_four(monkeypatch):
    monkeypatch.setenv("M3_DOC_CAPTURE_WORKERS", "999")
    assert doc_capture_worker_count() == 64


def test_doc_workers_floor_at_one(monkeypatch):
    monkeypatch.setenv("M3_DOC_CAPTURE_WORKERS", "0")
    assert doc_capture_worker_count() == 1


def test_sam_files_worker_cap_bounds_default_and_explicit(monkeypatch):
    monkeypatch.delenv("M3_SAM_FILES_MAX_WORKERS", raising=False)
    monkeypatch.setenv("M3_DOC_CAPTURE_WORKERS", "96")
    assert sam_files_worker_count() == 12
    assert sam_files_worker_count(96) == 16
    assert sam_files_worker_count(10) == 10
    assert sam_files_worker_count(2) == 2
    monkeypatch.setenv("M3_DOC_CAPTURE_WORKERS", "4")
    assert sam_files_worker_count() == 4
    monkeypatch.setenv("M3_DOC_CAPTURE_WORKERS", "96")
    monkeypatch.setenv("M3_SAM_FILES_MAX_WORKERS", "16")
    assert sam_files_worker_count() == 16
    monkeypatch.setenv("M3_SAM_FILES_MAX_WORKERS", "999")
    assert sam_files_worker_count() == 16
