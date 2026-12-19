import io
import json
import zipfile
from datetime import UTC, datetime

from app.ingestion.budget_extractor import TenderDocument, extract_tender_budget


def test_tier1_portal_html_metadata_and_dummy_rejection() -> None:
    html_valid = """
    <table>
      <tr><th>Tender Fee in Rs.</th><td>5,000</td></tr>
      <tr><th>Tender Value in ₹</th><td>4,50,00,000</td></tr>
    </table>
    """
    res = extract_tender_budget("TND_HTML_1", portal_html=html_valid)
    payload = json.loads(res.to_json())
    assert payload["tender_id"] == "TND_HTML_1"
    assert payload["addendum_checked"] is True
    assert payload["latest_document_used"] == "HTML"
    assert payload["is_revised_by_addendum"] is False
    assert payload["budget_amount_inr"] == 45_000_000
    assert payload["extraction_method"] == "PORTAL_HTML"
    assert payload["confidence"] == "HIGH"

    # Dummy/placeholder HTML values (0.00, NA, Refer Document, 100) must be rejected -> fallback to NIT
    html_dummy = """
    <table>
      <tr><th>Tender Value in ₹</th><td>0.00</td></tr>
      <tr><th>Estimated Cost</th><td>Refer Document</td></tr>
    </table>
    """
    nit_doc = TenderDocument(
        filename="Tendernotice_1.pdf",
        doc_type="NIT",
        published_at=datetime(2026, 12, 10, tzinfo=UTC),
        text="Tender Fee: Rs. 10,000\nEstimated Cost of Work: Rs. 12.5 Lakhs (Excluding GST)",
    )
    res2 = extract_tender_budget("TND_HTML_DUMMY", portal_html=html_dummy, documents=[nit_doc])
    assert res2.budget_amount_inr == 1_250_000
    assert res2.extraction_method == "NIT_PDF"
    assert res2.tax_status == "exclusive"


def test_chronological_corrigendum_overrides_html_and_nit() -> None:
    html = "<table><tr><th>Tender Value in ₹</th><td>2,00,00,000</td></tr></table>"
    nit = TenderDocument(
        filename="Tendernotice_1.pdf",
        published_at=datetime(2026, 12, 1, tzinfo=UTC),
        text="Estimated Cost: ₹ 2.00 Crore",
    )
    corr_old = TenderDocument(
        filename="Corrigendum_1.pdf",
        published_at=datetime(2026, 12, 5, tzinfo=UTC),
        text="Revised Estimated Cost: ₹ 2.50 Crore",
    )
    corr_new = TenderDocument(
        filename="Corrigendum_2.pdf",
        published_at=datetime(2026, 12, 12, tzinfo=UTC),
        text="Revised Estimated Cost: ₹ 3.25 Crore (Inclusive of GST)",
    )

    res = extract_tender_budget("TND_CORR", portal_html=html, documents=[nit, corr_old, corr_new])
    assert res.latest_document_used == "Corrigendum_2.pdf"
    assert res.is_revised_by_addendum is True
    assert res.budget_amount_inr == 32_500_000
    assert res.extraction_method == "ADDENDUM_PDF"
    assert res.tax_status == "inclusive"
    assert res.confidence == "HIGH"


def test_tier3_corrigendum_delta_and_boq_xlsx_crosscheck() -> None:
    nit = TenderDocument(
        filename="Tendernotice_1.pdf",
        published_at=datetime(2026, 12, 1, tzinfo=UTC),
        text="Amount Put to Tender: Rs. 1,00,00,000",
    )
    addendum = TenderDocument(
        filename="Addendum_1.pdf",
        published_at=datetime(2026, 12, 6, tzinfo=UTC),
        text="Note: Estimated cost increased by ₹ 15 Lakhs due to extra culvert.",
    )
    res_delta = extract_tender_budget("TND_DELTA", documents=[nit, addendum])
    assert res_delta.budget_amount_inr == 11_500_000
    assert res_delta.is_revised_by_addendum is True
    assert res_delta.extraction_method == "ADDENDUM_PDF"
    assert res_delta.confidence == "MEDIUM"
    assert "10000000 + 1500000 = 11500000" in res_delta.notes

    # Minimal in-memory XLSX BOQ test
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "xl/sharedStrings.xml",
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>Grand Total</t></si></sst>',
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1"><v>7850000</v></c></row>'
            "</sheetData></worksheet>",
        )
    boq = TenderDocument(filename="BOQ_123.xlsx", doc_type="BOQ", content_bytes=buf.getvalue())
    res_boq = extract_tender_budget("TND_BOQ", documents=[boq])
    assert res_boq.budget_amount_inr == 7_850_000
    assert res_boq.extraction_method == "BOQ_SHEET"
    assert res_boq.confidence == "MEDIUM"


def test_tier4_emd_back_calculation_and_word_conflict_and_ocr() -> None:
    # EMD back-calculation (Corrigendum revises EMD from 2L to 4L -> 20x=80L, 50x=2Cr)
    nit = TenderDocument(filename="NIT.pdf", published_at=datetime(2026, 12, 1, tzinfo=UTC), text="EMD: Rs. 2,00,000")
    corr = TenderDocument(
        filename="Corrigendum_EMD.pdf",
        published_at=datetime(2026, 12, 3, tzinfo=UTC),
        text="Earnest Money Deposit (EMD) revised to Rs. 4,00,000",
    )
    res_emd = extract_tender_budget("TND_EMD", documents=[nit, corr])
    assert res_emd.extraction_method == "EMD_ESTIMATE"
    assert res_emd.confidence == "LOW"
    assert res_emd.emd_amount_inr == 400_000
    assert res_emd.budget_amount_inr is None
    assert res_emd.budget_range_inr == {"min": 8_000_000, "max": 20_000_000}

    # Word vs Figure conflict check + OCR callback test on minimal empty PDF header
    scanned = TenderDocument(
        filename="Scanned_NIT.pdf",
        content_bytes=b"%PDF-1.4\n%%EOF",
        ocr_callback=lambda _b: "Estimated Cost: Rs. 45,00,000 (Rupees Fifty Lakhs Only)",
    )
    res_ocr = extract_tender_budget("TND_OCR", documents=[scanned])
    assert res_ocr.budget_amount_inr == 4_500_000
    assert "OCR used" in res_ocr.notes
    assert "Word vs figure conflict" in res_ocr.notes
