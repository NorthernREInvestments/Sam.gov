"""Bounded doc-capture worker knobs (no live SAM / OpenAI)."""

import os
from unittest.mock import patch

from m3.research.auto_pipeline import doc_capture_worker_count


def test_doc_workers_default_ten(monkeypatch):
    monkeypatch.delenv("M3_DOC_CAPTURE_WORKERS", raising=False)
    assert doc_capture_worker_count() == 10


def test_doc_workers_cap_at_twenty(monkeypatch):
    monkeypatch.setenv("M3_DOC_CAPTURE_WORKERS", "99")
    assert doc_capture_worker_count() == 20


def test_doc_workers_floor_at_one(monkeypatch):
    monkeypatch.setenv("M3_DOC_CAPTURE_WORKERS", "0")
    assert doc_capture_worker_count() == 1
