from __future__ import annotations

import io
import json
import re
import zipfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Literal
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup

from app.ingestion.normalize import clean_text, ensure_utc, parse_amount

DocumentType = Literal["CORRIGENDUM", "ADDENDUM", "PRE_BID", "NIT", "GEM_BID", "BOQ", "OTHER"]
ExtractionMethod = Literal[
    "PORTAL_HTML",
    "ADDENDUM_PDF",
    "BOQ_SHEET",
    "EMD_ESTIMATE",
    "NIT_PDF",
    "UNDISCLOSED",
]
ConfidenceLevel = Literal["HIGH", "MEDIUM", "LOW"]
TaxStatus = Literal["inclusive", "exclusive", "unspecified"]

_CORRIGENDUM_PRIORITY_TYPES = {"CORRIGENDUM", "ADDENDUM", "PRE_BID"}

_REJECTED_HTML_VALUES = {
    "0",
    "0.0",
    "0.00",
    "na",
    "n/a",
    "nil",
    "none",
    "not applicable",
    "hidden",
    "refer document",
    "refer nit",
    "as per nit",
    "as per document",
    "-",
    "--",
}

_BUDGET_KEYWORDS_RE = re.compile(
    r"(?:"
    r"revised\s+estimated\s+(?:cost|value)"
    r"|amended\s+(?:estimated\s+)?(?:cost|value)"
    r"|corrected\s+(?:estimated\s+)?(?:cost|value)"
    r"|estimated\s+bid\s+value"
    r"|estimated\s+cost(?:\s+of\s+work)?"
    r"|estimated\s+(?:tender\s+)?value"
    r"|amount\s+put\s+to\s+tender"
    r"|put\s+to\s+tender"
    r"|tender\s+value(?:\s+in\s*(?:₹|rs\.?|inr))?"
    r"|total\s+project\s+cost"
    r"|sanctioned\s+cost"
    r"|approximate\s+(?:cost|value)"
    r")",
    re.I,
)

_NON_BUDGET_FEE_RE = re.compile(
    r"(?:tender\s+fee|document\s+fee|processing\s+fee|bid\s+processing|cost\s+of\s+tender\s+document"
    r"|earnest\s+money|\bemd\b|performance\s+security)",
    re.I,
)

_EMD_LINE_RE = re.compile(r"(?:earnest\s+money(?:\s+deposit)?|\bemd\b)", re.I)

_CURRENCY_UNIT_RE = re.compile(
    r"(?:(?:₹|rs\.?|inr)\s*)?([0-9][0-9,]*(?:\.[0-9]+)?)\s*(crores?|cr\.?|lakhs?|lacs?)\b",
    re.I,
)
_CURRENCY_PLAIN_RE = re.compile(
    r"(?:₹|rs\.?|inr)\s*[:\-]?\s*([0-9][0-9,]*(?:\.[0-9]+)?)",
    re.I,
)
_NUMBER_AFTER_LABEL_RE = re.compile(r"[:\-]\s*([0-9][0-9,]*(?:\.[0-9]+)?)\b")

_DELTA_INCREASE_RE = re.compile(
    r"(?:estimated\s+(?:cost|value)|tender\s+value|budget)\s+(?:is\s+)?(?:increased|enhanced|raised)\s+by\s+"
    r"(?:(?:₹|rs\.?|inr)\s*)?([0-9][0-9,]*(?:\.[0-9]+)?)\s*(crores?|cr\.?|lakhs?|lacs?)?",
    re.I,
)
_DELTA_DECREASE_RE = re.compile(
    r"(?:estimated\s+(?:cost|value)|tender\s+value|budget)\s+(?:is\s+)?(?:decreased|reduced|lowered)\s+by\s+"
    r"(?:(?:₹|rs\.?|inr)\s*)?([0-9][0-9,]*(?:\.[0-9]+)?)\s*(crores?|cr\.?|lakhs?|lacs?)?",
    re.I,
)
_QTY_CHANGE_RE = re.compile(
    r"quantity\s+(?:is\s+)?(?:reduced|decreased|increased|revised|changed)\s+from\s+"
    r"([0-9]+(?:\.[0-9]+)?)\s+to\s+([0-9]+(?:\.[0-9]+)?)",
    re.I,
)

_TAX_INCLUSIVE_RE = re.compile(r"\b(?:inclusive|incl\.?|including)\s+(?:of\s+)?(?:gst|taxes?)\b", re.I)
_TAX_EXCLUSIVE_RE = re.compile(r"\b(?:exclusive|excl\.?|excluding)\s+(?:of\s+)?(?:gst|taxes?)\b", re.I)

_WORDS_IN_PARENS_RE = re.compile(r"\((?:rupees|inr|rs\.?)?\s*([a-z\-\s]+?)\s*(?:only)?\)", re.I)

_WORD_NUMS = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}
_WORD_SCALES = {
    "hundred": 100,
    "thousand": 1_000,
    "lakh": 100_000,
    "lakhs": 100_000,
    "lac": 100_000,
    "lacs": 100_000,
    "crore": 10_000_000,
    "crores": 10_000_000,
}


@dataclass(slots=True)
class TenderDocument:
    """Represents a tender document discovered on a portal (NIT, Corrigendum, GeM PDF, BOQ)."""

    filename: str
    doc_type: DocumentType | None = None
    published_at: datetime | None = None
    content_bytes: bytes | None = None
    text: str | None = None
    ocr_callback: Callable[[bytes], str] | None = None


@dataclass(slots=True)
class BudgetExtractionResult:
    """Strict JSON output schema for the Indian Public Procurement Budget Extraction Agent."""

    tender_id: str
    addendum_checked: bool = True
    latest_document_used: str = "UNDISCLOSED"
    is_revised_by_addendum: bool = False
    budget_amount_inr: int | None = None
    budget_range_inr: dict[str, int | None] = field(default_factory=lambda: {"min": None, "max": None})
    original_raw_text: str = ""
    tax_status: TaxStatus = "unspecified"
    emd_amount_inr: int | None = None
    extraction_method: ExtractionMethod = "UNDISCLOSED"
    confidence: ConfidenceLevel = "LOW"
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)


def classify_document_type(filename: str, label: str = "") -> DocumentType:
    """Classify a tender document from its filename or link label."""
    combined = f"{filename} {label}".lower()
    if "corrigendum" in combined:
        return "CORRIGENDUM"
    if "addendum" in combined:
        return "ADDENDUM"
    if "pre-bid" in combined or "prebid" in combined or "clarification" in combined:
        return "PRE_BID"
    if combined.strip().endswith((".xls", ".xlsx", ".csv")) or "boq" in combined:
        return "BOQ"
    if "gem-bidding" in combined or "showbiddocument" in combined:
        return "GEM_BID"
    if "tendernotice" in combined or "nit" in combined or combined.strip().endswith(".pdf"):
        return "NIT"
    return "OTHER"


def sort_documents_chronologically(documents: list[TenderDocument]) -> list[TenderDocument]:
    """Sort documents with Corrigendums/Addendums first, newest upload date first."""

    def _sort_key(item: tuple[int, TenderDocument]) -> tuple[int, int, float, int]:
        idx, doc = item
        dtype = doc.doc_type or classify_document_type(doc.filename)
        is_addendum = 0 if dtype in _CORRIGENDUM_PRIORITY_TYPES else 1
        pub_utc = ensure_utc(doc.published_at)
        has_date = 0 if pub_utc is not None else 1
        ts = -pub_utc.timestamp() if pub_utc is not None else 0.0
        return (is_addendum, has_date, ts, idx)

    return [doc for _, doc in sorted(enumerate(documents), key=_sort_key)]


def normalize_indian_amount(raw_number: str, unit: str | None = None) -> int | None:
    """Convert numeric string + optional Crore/Lakh unit into an exact integer INR amount."""
    num = parse_amount(raw_number)
    if num is None:
        return None
    if unit:
        u = unit.lower()
        mult = 10_000_000 if u.startswith("cr") else 100_000
        return int(round(num * mult))
    return int(round(num))


def parse_indian_words_amount(words: str) -> int | None:
    """Parse Indian English number words (e.g., 'Forty-Five Lakhs') into integer INR."""
    tokens = re.findall(r"[a-z]+", words.lower())
    if not tokens:
        return None
    total = 0
    current = 0
    matched_any = False
    for tok in tokens:
        if tok in ("and", "rupees", "rupee", "inr", "only", "point"):
            continue
        if tok in _WORD_NUMS:
            current += _WORD_NUMS[tok]
            matched_any = True
        elif tok == "hundred":
            current = (current or 1) * 100
            matched_any = True
        elif tok in _WORD_SCALES:
            scale = _WORD_SCALES[tok]
            total += (current or 1) * scale
            current = 0
            matched_any = True
        else:
            return None
    if not matched_any:
        return None
    return total + current


def detect_tax_status(text: str) -> TaxStatus:
    """Detect whether text specifies GST inclusion or exclusion."""
    if _TAX_INCLUSIVE_RE.search(text):
        return "inclusive"
    if _TAX_EXCLUSIVE_RE.search(text):
        return "exclusive"
    return "unspecified"


def _extract_amount_from_snippet(snippet: str) -> int | None:
    """Extract an INR integer from a single line/snippet containing currency or units."""
    m_unit = _CURRENCY_UNIT_RE.search(snippet)
    if m_unit:
        return normalize_indian_amount(m_unit.group(1), m_unit.group(2))

    m_plain = _CURRENCY_PLAIN_RE.search(snippet)
    if m_plain:
        raw = m_plain.group(1)
        val = normalize_indian_amount(raw)
        if val is not None and (val >= 1000 or "," in raw):
            return val

    m_label = _NUMBER_AFTER_LABEL_RE.search(snippet)
    if m_label:
        raw = m_label.group(1)
        val = normalize_indian_amount(raw)
        if val is not None and (val >= 1000 or "," in raw):
            return val
    return None


def _read_document_text(doc: TenderDocument, max_pages: int = 10) -> tuple[str, bool]:
    """Return (extracted_text, used_ocr) for a TenderDocument."""
    if doc.text is not None:
        return doc.text, False
    raw = doc.content_bytes or b""
    if not raw:
        return "", False

    if raw.lstrip().startswith(b"%PDF-"):
        try:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(raw))
            pages = [(p.extract_text() or "") for p in reader.pages[:max_pages]]
            joined = "\n".join(pages).strip()
            if joined:
                return joined, False
        except Exception:
            joined = ""
        if doc.ocr_callback is not None:
            ocr_text = (doc.ocr_callback(raw) or "").strip()
            if ocr_text:
                return ocr_text, True
        return "", False

    return raw.decode("utf-8", errors="ignore"), False


def _extract_budget_from_text(text: str) -> tuple[int, str] | None:
    """Find the strongest budget keyword match in text, ignoring Tender Fee / EMD lines."""
    for raw_line in text.splitlines():
        line = clean_text(raw_line)
        if not line:
            continue
        if not _BUDGET_KEYWORDS_RE.search(line):
            continue
        # Delta statements ("increased/reduced by ...") must be handled in Tier 3, not as absolute totals.
        if _DELTA_INCREASE_RE.search(line) or _DELTA_DECREASE_RE.search(line) or _QTY_CHANGE_RE.search(line):
            continue
        # Guard: if Tender Fee or EMD appears before budget keyword on the same line,
        # extract only from the budget segment onward instead of skipping or picking EMD.
        search_segment = line
        if _NON_BUDGET_FEE_RE.search(line):
            budget_pos = _BUDGET_KEYWORDS_RE.search(line).start()  # type: ignore[union-attr]
            fee_pos = _NON_BUDGET_FEE_RE.search(line).start()  # type: ignore[union-attr]
            if fee_pos < budget_pos:
                search_segment = line[budget_pos:]
        amount = _extract_amount_from_snippet(search_segment)
        if amount is not None and amount > 100:
            return amount, search_segment[:240]
    return None


def _extract_emd_from_text(text: str) -> tuple[int, str] | None:
    """Extract an EMD value in INR from text, ignoring exempted/zero markers."""
    for raw_line in text.splitlines():
        line = clean_text(raw_line)
        if not line or not _EMD_LINE_RE.search(line):
            continue
        if re.search(r"\b(?:exempt|exempted|nil|n/?a)\b", line, re.I):
            continue
        val = _extract_amount_from_snippet(line)
        if val is not None and val > 0:
            return val, line[:240]
    return None


def _extract_tier1_html(portal_html: str | None, html_metadata: dict[str, str] | None) -> tuple[int, str, TaxStatus] | None:
    """Tier 1: Structured HTML / Portal Metadata extraction with dummy-value rejection."""
    candidates: list[tuple[str, str]] = []
    if html_metadata:
        for k, v in html_metadata.items():
            candidates.append((clean_text(k), clean_text(v)))

    if portal_html:
        soup = BeautifulSoup(portal_html, "html.parser")
        for row in soup.select("tr"):
            cells = [clean_text(c.get_text(" ", strip=True)) for c in row.find_all(["th", "td"])]
            for i in range(len(cells) - 1):
                if cells[i] and cells[i + 1]:
                    candidates.append((cells[i], cells[i + 1]))

    for label, val_text in candidates:
        if not _BUDGET_KEYWORDS_RE.search(label):
            continue
        if _NON_BUDGET_FEE_RE.search(label):
            continue
        lowered = val_text.strip().lower()
        if not lowered or lowered in _REJECTED_HTML_VALUES or any(tok in lowered for tok in ("hidden", "refer", "not applicable")):
            continue
        amount = _extract_amount_from_snippet(f"{label}: {val_text}")
        if amount is None:
            raw_num = parse_amount(val_text)
            if raw_num is not None:
                amount = int(round(raw_num))
        if amount is None or amount <= 100:
            continue
        return amount, f"{label}: {val_text}"[:240], detect_tax_status(f"{label} {val_text}")
    return None


def _extract_boq_total(doc: TenderDocument) -> tuple[int, str] | None:
    """Tier 3 BOQ Cross-Check for CSV/text or XLSX sheets without external dependencies."""
    raw = doc.content_bytes or b""
    text = doc.text or ""
    if raw and zipfile.is_zipfile(io.BytesIO(raw)):
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                shared: list[str] = []
                if "xl/sharedStrings.xml" in zf.namelist():
                    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                    for si in root.iter():
                        if si.tag.endswith("}t") and si.text:
                            shared.append(si.text)
                sheet_lines: list[str] = []
                for name in sorted(zf.namelist()):
                    if name.startswith("xl/worksheets/sheet") and name.endswith(".xml"):
                        sroot = ET.fromstring(zf.read(name))
                        for row in sroot.iter():
                            if not row.tag.endswith("}row"):
                                continue
                            vals: list[str] = []
                            for c in row:
                                c_type = c.attrib.get("t", "")
                                v_el = next((ch for ch in c if ch.tag.endswith("}v")), None)
                                if v_el is None or v_el.text is None:
                                    continue
                                if c_type == "s" and v_el.text.isdigit():
                                    idx = int(v_el.text)
                                    vals.append(shared[idx] if idx < len(shared) else v_el.text)
                                else:
                                    vals.append(v_el.text)
                            if vals:
                                sheet_lines.append(" ".join(vals))
                text = "\n".join(sheet_lines)
        except Exception:
            text = ""
    elif not text and raw:
        text = raw.decode("utf-8", errors="ignore")

    for raw_line in text.splitlines():
        line = clean_text(raw_line)
        if not line:
            continue
        if re.search(r"\b(?:grand\s+total|estimated\s+total|total\s+estimated\s+cost|total\s+amount)\b", line, re.I):
            nums = re.findall(r"([0-9][0-9,]*(?:\.[0-9]+)?)", line)
            for raw_num in reversed(nums):
                val = normalize_indian_amount(raw_num)
                if val is not None and val > 100:
                    return val, line[:240]
    return None


def _check_word_figure_conflict(snippet: str, figure_inr: int) -> str | None:
    """Flag if words inside parentheses disagree with the extracted numeric figure."""
    m = _WORDS_IN_PARENS_RE.search(snippet)
    if not m:
        return None
    word_val = parse_indian_words_amount(m.group(1))
    if word_val is None or word_val == 0:
        return None
    if abs(word_val - figure_inr) / max(figure_inr, 1) > 0.01:
        return f"Word vs figure conflict: figure={figure_inr} vs words='{m.group(1).strip()}' ({word_val})."
    return None


def extract_tender_budget(
    tender_id: str,
    *,
    portal_html: str | None = None,
    html_metadata: dict[str, str] | None = None,
    documents: list[TenderDocument] | None = None,
) -> BudgetExtractionResult:
    """Run the 4-tier Corrigendum-first Indian tender budget extraction pipeline."""
    ordered_docs = sort_documents_chronologically(list(documents or []))
    addendum_docs = [
        d for d in ordered_docs
        if (d.doc_type or classify_document_type(d.filename)) in _CORRIGENDUM_PRIORITY_TYPES
    ]
    primary_docs = [
        d for d in ordered_docs
        if (d.doc_type or classify_document_type(d.filename)) in ("NIT", "GEM_BID", "OTHER")
    ]
    boq_docs = [
        d for d in ordered_docs
        if (d.doc_type or classify_document_type(d.filename)) == "BOQ"
    ]

    notes: list[str] = []
    cached_texts: dict[int, str] = {}

    def _get_text(doc: TenderDocument) -> str:
        key = id(doc)
        if key not in cached_texts:
            txt, used_ocr = _read_document_text(doc)
            if used_ocr:
                notes.append(f"OCR used for scanned PDF {doc.filename}.")
            cached_texts[key] = txt
        return cached_texts[key]

    # Step 1 & Tier 2 (Addendum/Corrigendum PDFs first)
    for doc in addendum_docs:
        txt = _get_text(doc)
        found = _extract_budget_from_text(txt)
        if found is not None:
            amount, snippet = found
            conflict = _check_word_figure_conflict(snippet, amount)
            if conflict:
                notes.append(conflict)
            return BudgetExtractionResult(
                tender_id=tender_id,
                addendum_checked=True,
                latest_document_used=doc.filename,
                is_revised_by_addendum=True,
                budget_amount_inr=amount,
                original_raw_text=snippet,
                tax_status=detect_tax_status(txt),
                extraction_method="ADDENDUM_PDF",
                confidence="HIGH",
                notes=" ".join(notes).strip(),
            )

    # Check if an Addendum specifies a delta change against base NIT/HTML
    base_value: int | None = None
    base_doc_name = ""
    tier1 = _extract_tier1_html(portal_html, html_metadata)
    if tier1 is not None:
        base_value = tier1[0]
        base_doc_name = "HTML"

    nit_found: tuple[int, str, str, str] | None = None
    for doc in primary_docs:
        txt = _get_text(doc)
        found = _extract_budget_from_text(txt)
        if found is not None:
            nit_found = (found[0], found[1], doc.filename, txt)
            if base_value is None:
                base_value = found[0]
                base_doc_name = doc.filename
            break

    # Tier 3a: Corrigendum Delta math
    if base_value is not None:
        for doc in addendum_docs:
            txt = _get_text(doc)
            inc = _DELTA_INCREASE_RE.search(txt)
            if inc:
                delta = normalize_indian_amount(inc.group(1), inc.group(2)) or 0
                revised = base_value + delta
                notes.append(f"Delta applied from {doc.filename}: {base_value} + {delta} = {revised} (base: {base_doc_name}).")
                return BudgetExtractionResult(
                    tender_id=tender_id,
                    addendum_checked=True,
                    latest_document_used=doc.filename,
                    is_revised_by_addendum=True,
                    budget_amount_inr=revised,
                    original_raw_text=clean_text(inc.group(0))[:240],
                    tax_status=detect_tax_status(txt),
                    extraction_method="ADDENDUM_PDF",
                    confidence="MEDIUM",
                    notes=" ".join(notes).strip(),
                )
            dec = _DELTA_DECREASE_RE.search(txt)
            if dec:
                delta = normalize_indian_amount(dec.group(1), dec.group(2)) or 0
                revised = max(0, base_value - delta)
                notes.append(f"Delta applied from {doc.filename}: {base_value} - {delta} = {revised} (base: {base_doc_name}).")
                return BudgetExtractionResult(
                    tender_id=tender_id,
                    addendum_checked=True,
                    latest_document_used=doc.filename,
                    is_revised_by_addendum=True,
                    budget_amount_inr=revised,
                    original_raw_text=clean_text(dec.group(0))[:240],
                    tax_status=detect_tax_status(txt),
                    extraction_method="ADDENDUM_PDF",
                    confidence="MEDIUM",
                    notes=" ".join(notes).strip(),
                )
            qty = _QTY_CHANGE_RE.search(txt)
            if qty:
                old_q, new_q = float(qty.group(1)), float(qty.group(2))
                if old_q > 0:
                    revised = int(round(base_value * (new_q / old_q)))
                    notes.append(
                        f"Quantity delta applied from {doc.filename}: {base_value} * ({new_q}/{old_q}) = {revised}."
                    )
                    return BudgetExtractionResult(
                        tender_id=tender_id,
                        addendum_checked=True,
                        latest_document_used=doc.filename,
                        is_revised_by_addendum=True,
                        budget_amount_inr=revised,
                        original_raw_text=clean_text(qty.group(0))[:240],
                        tax_status=detect_tax_status(txt),
                        extraction_method="ADDENDUM_PDF",
                        confidence="MEDIUM",
                        notes=" ".join(notes).strip(),
                    )

    # Tier 1: Structured HTML / Portal Metadata (when no addendum overrode it)
    if tier1 is not None:
        amount, snippet, tax = tier1
        return BudgetExtractionResult(
            tender_id=tender_id,
            addendum_checked=True,
            latest_document_used="HTML",
            is_revised_by_addendum=False,
            budget_amount_inr=amount,
            original_raw_text=snippet,
            tax_status=tax,
            extraction_method="PORTAL_HTML",
            confidence="HIGH",
            notes=" ".join(notes).strip(),
        )

    # Tier 2: Primary NIT / GeM Bid PDF
    if nit_found is not None:
        amount, snippet, filename, full_txt = nit_found
        conflict = _check_word_figure_conflict(snippet, amount)
        if conflict:
            notes.append(conflict)
        return BudgetExtractionResult(
            tender_id=tender_id,
            addendum_checked=True,
            latest_document_used=filename,
            is_revised_by_addendum=False,
            budget_amount_inr=amount,
            original_raw_text=snippet,
            tax_status=detect_tax_status(full_txt),
            extraction_method="NIT_PDF",
            confidence="HIGH",
            notes=" ".join(notes).strip(),
        )

    # Tier 3b: BOQ Excel/CSV cross-check
    for doc in boq_docs:
        boq_found = _extract_boq_total(doc)
        if boq_found is not None:
            amount, snippet = boq_found
            return BudgetExtractionResult(
                tender_id=tender_id,
                addendum_checked=True,
                latest_document_used=doc.filename,
                is_revised_by_addendum=False,
                budget_amount_inr=amount,
                original_raw_text=snippet,
                tax_status="unspecified",
                extraction_method="BOQ_SHEET",
                confidence="MEDIUM",
                notes=" ".join(notes).strip(),
            )

    # Tier 4: EMD-based back-calculation (2% - 5% norm -> 20x to 50x EMD)
    emd_sources: list[tuple[str, str, bool]] = []
    for doc in addendum_docs:
        emd_sources.append((doc.filename, _get_text(doc), True))
    if portal_html:
        emd_sources.append(("HTML", BeautifulSoup(portal_html, "html.parser").get_text("\n"), False))
    for doc in primary_docs:
        emd_sources.append((doc.filename, _get_text(doc), False))

    for doc_name, txt, is_addendum in emd_sources:
        emd_found = _extract_emd_from_text(txt)
        if emd_found is not None:
            emd_val, snippet = emd_found
            est_min = int(round(emd_val / 0.05))
            est_max = int(round(emd_val / 0.02))
            notes.append(
                f"Estimated range back-calculated from EMD {emd_val} INR assuming 2%-5% norm (20x-50x)."
            )
            return BudgetExtractionResult(
                tender_id=tender_id,
                addendum_checked=True,
                latest_document_used=doc_name,
                is_revised_by_addendum=is_addendum,
                budget_amount_inr=None,
                budget_range_inr={"min": est_min, "max": est_max},
                original_raw_text=snippet,
                tax_status=detect_tax_status(txt),
                emd_amount_inr=emd_val,
                extraction_method="EMD_ESTIMATE",
                confidence="LOW",
                notes=" ".join(notes).strip(),
            )

    return BudgetExtractionResult(
        tender_id=tender_id,
        addendum_checked=True,
        latest_document_used="HTML" if portal_html else (ordered_docs[0].filename if ordered_docs else "UNDISCLOSED"),
        is_revised_by_addendum=False,
        budget_amount_inr=None,
        original_raw_text="",
        tax_status="unspecified",
        emd_amount_inr=None,
        extraction_method="UNDISCLOSED",
        confidence="LOW",
        notes="No valid estimated cost, BOQ total, or numeric EMD found.",
    )
