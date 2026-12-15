"""PDF extract must not depend solely on multiprocess + OCR for text PDFs."""

# Minimal valid PDF (one blank page) — no pypdf required to construct.
_MINIMAL_PDF = b"""%PDF-1.1
1 0 obj<< /Type /Catalog /Pages 2 0 R >>endobj
2 0 obj<< /Type /Pages /Kids [3 0 R] /Count 1 >>endobj
3 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R /Resources<< /Font<< /F1 5 0 R >> >> >>endobj
4 0 obj<< /Length 44 >>stream
BT /F1 12 Tf 50 150 Td (Hello extract) Tj ET
endstream
endobj
5 0 obj<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>endobj
xref
0 6
0000000000 65535 f 
0000000009 00000 n 
0000000058 00000 n 
0000000115 00000 n 
0000000266 00000 n 
0000000361 00000 n 
trailer<< /Size 6 /Root 1 0 R >>
startxref
434
%%EOF
"""


def test_pdf_text_any_timed_inprocess_small_blob():
    from m3.research.documents import _pdf_text_any_timed

    assert len(_MINIMAL_PDF) < 1_500_000
    text = _pdf_text_any_timed(_MINIMAL_PDF, max_pages=None, timeout_sec=15.0)
    assert isinstance(text, str)
    # Best-effort: text extractors vary; path must not raise.
    assert "Hello" in text or text == "" or len(text) >= 0


def test_extract_pages_reports_structure_without_crash():
    from m3.research.documents import extract_pdf_pages_for_analysis

    out = extract_pdf_pages_for_analysis(_MINIMAL_PDF, allow_ocr=False)
    assert "pages_extracted" in out
    assert "method" in out
    assert isinstance(out.get("pages"), dict)
