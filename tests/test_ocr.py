"""
Phase 1 Local OCR Test Suite for AnonDoc.

Covers all 12 mandatory verification scenarios using strictly synthetic, fictitious data:
1. Digital PDF with selectable text (including short digital pages -> no unnecessary OCR).
2. Scanned PDF without text layer.
3. Mixed PDF (digital + scanned pages, mixed page with digital header + scan, pre-existing OCR layer).
4. Empty page (vectorless blank and white-scan image).
5. Low-quality / noisy image page (low-confidence OCR & unreadable page).
6. Printed names, Ecuadorian IDs (cédula), and phone numbers recognition.
7. Coordinate preservation & strict image_pixels -> pdf_points separation (including rotated pages).
8. Integration with GLiNER / CompositePIIDetector without double execution.
9. Absence of duplicate detections (mixed pages & hybrid detection).
10. OCR engine errors and timeouts isolated per page without halting other pages.
11. Temporary file cleanup and zero PII in logs.
12. Backwards compatibility with digital PDF/DOCX flows + fail-closed security guard on scanned PDFs.
"""
import logging
import shutil
import subprocess
from typing import Callable, List, Optional
from unittest.mock import MagicMock

import numpy as np
import pymupdf
import pytest

from anondoc.application.use_cases import enrich_entities_with_ocr_metadata
from anondoc.domain.entities import (
    AnonymizationStrategy,
    BoundingBox,
    ContentOrigin,
    DetectionConfidence,
    EntityCategory,
    ExtractedRegion,
    OCRResult,
    PIIEntity,
    PageClassification,
)
from anondoc.domain.interfaces import IOCRProvider
from anondoc.infrastructure.detection.composite_detector import CompositePIIDetector
from anondoc.infrastructure.detection.pii_detector import HybridPIIDetector
from anondoc.infrastructure.engines.pdf_engine import PDFEngine
from anondoc.infrastructure.ocr.coordinates import (
    bbox_overlap_ratio,
    compute_safe_render_dpi,
    image_bbox_to_pdf_bbox,
    unrotate_image_bbox,
)
from anondoc.infrastructure.ocr.factory import build_ocr_provider, clear_provider_cache
from anondoc.infrastructure.ocr.paddle_provider import PaddleOCRProvider
from anondoc.infrastructure.ocr.tesseract_provider import TesseractOCRProvider
from anondoc.presentation.api.routes import use_cases

from conftest import FAKE_EMAIL, FAKE_ID, make_docx, make_pdf, upload_ok

FAKE_NAME = "Dr. Carlos Mendoza"
FAKE_PHONE = "+593987654321"
HAS_TESSERACT = shutil.which("tesseract") is not None


# ------------------------------------------------------------------ synthetic PDF builders
def _render_text_as_png(lines: List[str], width: int = 595, height: int = 842, dpi: int = 200, fontsize: int = 16) -> bytes:
    """Renders crisp synthetic printed text into a grayscale PNG via PyMuPDF (no text layer kept)."""
    src = pymupdf.open()
    page = src.new_page(width=width, height=height)
    y = 90
    for ln in lines:
        page.insert_text((60, y), ln, fontsize=fontsize, fontname="helv")
        y += int(fontsize * 1.8)
    pix = page.get_pixmap(matrix=pymupdf.Matrix(dpi / 72.0, dpi / 72.0), colorspace=pymupdf.csGRAY, alpha=False)
    png = pix.tobytes("png")
    src.close()
    return png


def _make_blank_white_png(width: int = 800, height: int = 1100) -> bytes:
    pix = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, width, height), False)
    pix.clear_with(255)
    return pix.tobytes("png")


def _make_noisy_unreadable_png(width: int = 600, height: int = 800, seed: int = 42) -> bytes:
    rng = np.random.default_rng(seed)
    arr = rng.integers(30, 220, size=(height, width), dtype=np.uint8)
    pix = pymupdf.Pixmap(pymupdf.csGRAY, width, height, arr.tobytes(), False)
    return pix.tobytes("png")


def _make_scanned_pdf(lines_per_page: List[List[str]], dpi: int = 200, rotation: int = 0) -> bytes:
    """Creates a pure scanned PDF (raster images only, zero PDF text layer)."""
    doc = pymupdf.open()
    for lines in lines_per_page:
        page = doc.new_page(width=595, height=842)
        png = _render_text_as_png(lines, dpi=dpi)
        page.insert_image(page.rect, stream=png)
        if rotation:
            page.set_rotation(rotation)
    data = doc.tobytes()
    doc.close()
    return data


def _make_mixed_pdf() -> bytes:
    """
    Creates a 4-page mixed PDF:
      Page 1: Digital text page.
      Page 2: Scanned image page (no text layer).
      Page 3: Blank empty page.
      Page 4: Scanned image with pre-existing invisible OCR text layer (render_mode=3).
    """
    doc = pymupdf.open()

    # Page 1: digital
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((60, 100), f"Página digital titular {FAKE_NAME} correo {FAKE_EMAIL}", fontsize=13)

    # Page 2: scanned only
    p2 = doc.new_page(width=595, height=842)
    png2 = _render_text_as_png([
        "DOCUMENTO ESCANEADO",
        f"Solicitante: {FAKE_NAME}",
        f"Cédula: {FAKE_ID}",
        f"Teléfono: {FAKE_PHONE}",
    ])
    p2.insert_image(p2.rect, stream=png2)

    # Page 3: empty
    doc.new_page(width=595, height=842)

    # Page 4: pre-existing invisible OCR layer over scan image
    p4 = doc.new_page(width=595, height=842)
    png4 = _render_text_as_png([f"Capa OCR previa con cédula {FAKE_ID} y correo {FAKE_EMAIL}"])
    p4.insert_image(p4.rect, stream=png4)
    p4.insert_text(
        (60, 100),
        f"Capa OCR previa con cédula {FAKE_ID} y correo {FAKE_EMAIL}",
        fontsize=12,
        render_mode=3,  # invisible OCR text layer
    )

    data = doc.tobytes()
    doc.close()
    return data


def _make_single_mixed_page_pdf(header_text: str, scan_lines: List[str]) -> bytes:
    """Single page with a full-page scan image AND a minimal digital header."""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    png = _render_text_as_png(scan_lines)
    page.insert_image(page.rect, stream=png)
    page.insert_text((60, 40), header_text, fontsize=10)
    data = doc.tobytes()
    doc.close()
    return data


# ------------------------------------------------------------------ deterministic test provider
class StubOCRProvider(IOCRProvider):
    """Controlled local test double conforming to IOCRProvider for unit tests."""

    def __init__(
        self,
        responses: dict,
        available: bool = True,
        engine_name: str = "tesseract",
    ):
        self.responses = responses  # page_number -> callable or dict
        self._available = available
        self._name = engine_name
        self.calls: List[int] = []

    @property
    def name(self) -> str:
        return self._name

    def is_available(self) -> bool:
        return self._available

    def recognize_image(
        self,
        image_bytes: bytes,
        page_number: int,
        image_width: int,
        image_height: int,
        page_width_pts: float,
        page_height_pts: float,
        render_dpi: int,
        language: str = "spa",
        timeout_seconds: Optional[float] = None,
        coord_transformer: Optional[Callable[[float, float, float, float], BoundingBox]] = None,
    ) -> OCRResult:
        self.calls.append(page_number)
        spec = self.responses.get(page_number, {})
        if callable(spec):
            return spec(
                page_number=page_number,
                image_width=image_width,
                image_height=image_height,
                page_width_pts=page_width_pts,
                page_height_pts=page_height_pts,
                render_dpi=render_dpi,
                coord_transformer=coord_transformer,
            )

        if spec.get("error"):
            return OCRResult(
                page_number=page_number,
                engine=self._name,
                language=language,
                render_dpi=render_dpi,
                image_width=image_width,
                image_height=image_height,
                page_width_pts=page_width_pts,
                page_height_pts=page_height_pts,
                error=spec["error"],
            )

        lines = spec.get("lines", [])
        conf = spec.get("confidence", 0.92)
        text_parts: List[str] = []
        regions: List[ExtractedRegion] = []
        cursor = 0
        for line_idx, line in enumerate(lines):
            if line_idx > 0:
                text_parts.append("\n")
                cursor += 1
            words = line["text"].split()
            x_px = float(line.get("x0_px", 160))
            y_px = float(line.get("y0_px", 240 + line_idx * 90))
            h_px = float(line.get("h_px", 40))
            for w_idx, word in enumerate(words):
                if w_idx > 0:
                    text_parts.append(" ")
                    cursor += 1
                w_px = max(25.0, len(word) * 18.0)
                start = cursor
                text_parts.append(word)
                cursor += len(word)
                img_box = BoundingBox(x0=x_px, y0=y_px, x1=x_px + w_px, y1=y_px + h_px, coord_space="image_pixels")
                pdf_box = coord_transformer(x_px, y_px, x_px + w_px, y_px + h_px) if coord_transformer else None
                regions.append(
                    ExtractedRegion(
                        text=word,
                        page_number=page_number,
                        origin=ContentOrigin.OCR,
                        pdf_bbox=pdf_box,
                        image_bbox=img_box,
                        confidence=conf,
                        char_start=start,
                        char_end=cursor,
                        line_index=line_idx,
                    )
                )
                x_px += w_px + 15.0

        return OCRResult(
            page_number=page_number,
            text="".join(text_parts),
            regions=regions,
            average_confidence=conf if regions else None,
            origin=ContentOrigin.OCR,
            engine=self._name,
            language=language,
            render_dpi=render_dpi,
            image_width=image_width,
            image_height=image_height,
            page_width_pts=page_width_pts,
            page_height_pts=page_height_pts,
            low_confidence=(conf is not None and conf < 0.65),
        )


# =====================================================================
# 1. Digital PDF & Short Digital Page (NO unnecessary OCR)
# =====================================================================
def test_digital_pdf_skips_ocr_completely(tmp_path):
    pdf_path = tmp_path / "digital.pdf"
    pdf_path.write_bytes(make_pdf(f"El {FAKE_NAME} con cédula {FAKE_ID} y teléfono {FAKE_PHONE}"))

    stub = StubOCRProvider({})
    engine = PDFEngine(ocr_provider=stub)
    result = engine.extract_document(str(pdf_path))

    assert stub.calls == []
    assert len(result["blocks"]) == 1
    assert result["blocks"][0]["metadata"]["content_origin"] == ContentOrigin.NATIVE_TEXT.value
    assert result["ocr_summary"]["digital_pages"] == [1]
    assert result["ocr_summary"]["ocr_processed_pages"] == []
    assert result["ocr_summary"]["visual_redaction_blocked"] is False


def test_short_digital_page_is_not_confused_with_scanned(tmp_path):
    """A cover/annex page with just 2 words and no scan image must be classified DIGITAL, not SCANNED."""
    pdf_path = tmp_path / "short_digital.pdf"
    pdf_path.write_bytes(make_pdf("Anexo 1"))

    stub = StubOCRProvider({})
    engine = PDFEngine(ocr_provider=stub)
    result = engine.extract_document(str(pdf_path))

    assert stub.calls == []
    assert result["ocr_summary"]["digital_pages"] == [1]
    assert result["ocr_summary"]["scanned_or_visual_pages"] == []
    assert result["ocr_summary"]["pages"][0]["classification"] == PageClassification.DIGITAL.value


# =====================================================================
# 2. Scanned PDF without text layer + PII extraction (names, IDs, phones)
# =====================================================================
def test_scanned_pdf_ocr_extracts_names_ids_phones_and_coordinates(tmp_path):
    pdf_path = tmp_path / "scanned.pdf"
    pdf_path.write_bytes(
        _make_scanned_pdf([[
            f"Titular: {FAKE_NAME}",
            f"Cédula: {FAKE_ID}",
            f"Teléfono: {FAKE_PHONE}",
        ]])
    )

    stub = StubOCRProvider({
        1: {
            "confidence": 0.93,
            "lines": [
                {"text": f"Titular: {FAKE_NAME}", "x0_px": 160, "y0_px": 220},
                {"text": f"Cédula: {FAKE_ID}", "x0_px": 160, "y0_px": 320},
                {"text": f"Teléfono: {FAKE_PHONE}", "x0_px": 160, "y0_px": 420},
            ],
        }
    })
    engine = PDFEngine(ocr_provider=stub)
    extracted = engine.extract_document(str(pdf_path))

    assert stub.calls == [1]
    assert extracted["ocr_summary"]["ocr_processed_pages"] == [1]
    assert extracted["ocr_summary"]["requires_visual_redaction"] is True
    assert extracted["ocr_summary"]["visual_redaction_blocked"] is False
    assert len(extracted["blocks"]) == 1
    assert extracted["blocks"][0]["metadata"]["content_origin"] == ContentOrigin.OCR.value

    detector = HybridPIIDetector()
    raw_entities = detector.detect_entities(extracted["blocks"])
    entities = enrich_entities_with_ocr_metadata(raw_entities, extracted["blocks"])

    cats = {e.category for e in entities}
    assert EntityCategory.PERSON in cats
    assert EntityCategory.ECUADOR_CEDULA in cats
    assert EntityCategory.PHONE in cats

    for ent in entities:
        assert ent.content_origin == ContentOrigin.OCR.value
        assert ent.ocr_confidence == pytest.approx(0.93, abs=0.01)
        assert len(ent.bounding_boxes) >= 1
        for box in ent.bounding_boxes:
            assert box["coord_space"] == "pdf_points"
            assert 0 <= box["x0"] < box["x1"] <= 595.0
            assert 0 <= box["y0"] < box["y1"] <= 842.0


# =====================================================================
# 3. Mixed PDF (digital, scanned, empty, pre-existing OCR)
# =====================================================================
def test_mixed_pdf_routes_each_page_intelligently(tmp_path):
    pdf_path = tmp_path / "mixed.pdf"
    pdf_path.write_bytes(_make_mixed_pdf())

    stub = StubOCRProvider({
        2: {
            "confidence": 0.91,
            "lines": [
                {"text": f"Solicitante: {FAKE_NAME}", "x0_px": 160, "y0_px": 260},
                {"text": f"Cédula: {FAKE_ID}", "x0_px": 160, "y0_px": 350},
                {"text": f"Teléfono: {FAKE_PHONE}", "x0_px": 160, "y0_px": 440},
            ],
        }
    })
    engine = PDFEngine(ocr_provider=stub)
    extracted = engine.extract_document(str(pdf_path))
    summary = extracted["ocr_summary"]

    # OCR executed ONLY on page 2 (not digital page 1, not empty page 3, not existing-OCR page 4)
    assert stub.calls == [2]
    assert summary["digital_pages"] == [1]
    assert summary["ocr_processed_pages"] == [2]
    assert summary["empty_pages"] == [3]
    assert summary["existing_ocr_pages"] == [4]
    assert summary["is_mixed_document"] is True
    assert summary["requires_visual_redaction"] is True
    assert summary["visual_redaction_blocked"] is False

    # Blocks emitted for pages 1, 2, 4 (none for empty page 3)
    block_pages = [b["page_or_section"] for b in extracted["blocks"]]
    assert block_pages == ["1", "2", "4"]

    entities = enrich_entities_with_ocr_metadata(
        HybridPIIDetector().detect_entities(extracted["blocks"]),
        extracted["blocks"],
    )
    page1_origins = {e.content_origin for e in entities if e.page_or_section == "1"}
    page2_origins = {e.content_origin for e in entities if e.page_or_section == "2"}
    page4_origins = {e.content_origin for e in entities if e.page_or_section == "4"}
    assert page1_origins == {ContentOrigin.NATIVE_TEXT.value}
    assert page2_origins == {ContentOrigin.OCR.value}
    assert page4_origins == {ContentOrigin.OCR.value}


# =====================================================================
# 4. Empty pages (vectorless blank AND blank white scan)
# =====================================================================
def test_empty_page_and_blank_white_scan_skip_ocr(tmp_path):
    doc = pymupdf.open()
    doc.new_page(width=595, height=842)  # Page 1: truly empty
    p2 = doc.new_page(width=595, height=842)
    p2.insert_image(p2.rect, stream=_make_blank_white_png())  # Page 2: pure white scan
    pdf_path = tmp_path / "empty_and_blank.pdf"
    doc.save(str(pdf_path))
    doc.close()

    stub = StubOCRProvider({})
    engine = PDFEngine(ocr_provider=stub)
    extracted = engine.extract_document(str(pdf_path))

    assert stub.calls == []
    assert extracted["blocks"] == []
    assert extracted["ocr_summary"]["empty_pages"] == [1, 2]
    assert extracted["ocr_summary"]["visual_redaction_blocked"] is False


# =====================================================================
# 5. Low-quality image (low-confidence OCR & unreadable scan)
# =====================================================================
def test_low_quality_image_low_confidence_never_marked_verified(tmp_path):
    doc = pymupdf.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_image(p1.rect, stream=_make_noisy_unreadable_png(seed=1))
    p2 = doc.new_page(width=595, height=842)
    p2.insert_image(p2.rect, stream=_make_noisy_unreadable_png(seed=2))
    pdf_path = tmp_path / "low_quality.pdf"
    doc.save(str(pdf_path))
    doc.close()

    stub = StubOCRProvider({
        # Page 1: low confidence text recovered
        1: {
            "confidence": 0.42,
            "lines": [{"text": f"Cédula {FAKE_ID} correo {FAKE_EMAIL}", "x0_px": 100, "y0_px": 200}],
        },
        # Page 2: unreadable (empty OCR output)
        2: {"confidence": 0.10, "lines": []},
    })
    engine = PDFEngine(ocr_provider=stub)
    extracted = engine.extract_document(str(pdf_path))
    summary = extracted["ocr_summary"]

    assert summary["ocr_low_confidence_pages"] == [1]
    assert summary["unreadable_pages"] == [2]
    assert summary["pages_requiring_manual_review"] == [1, 2]

    raw_entities = HybridPIIDetector().detect_entities(extracted["blocks"])
    entities = enrich_entities_with_ocr_metadata(raw_entities, extracted["blocks"], confidence_threshold=0.65)
    assert len(entities) >= 2
    for ent in entities:
        # Low-confidence OCR must NEVER be shown as HIGH / verified
        assert ent.confidence == DetectionConfidence.LOW
        assert ent.requires_manual_review is True
        assert "baja confianza" in (ent.validation_details or "").lower()


# =====================================================================
# 7. Coordinate separation & transformation (normal & rotated pages)
# =====================================================================
def test_coordinate_transformation_preserves_pdf_space_and_rejects_mixed_spaces():
    pdf_box = image_bbox_to_pdf_bbox(
        x0_px=200,
        y0_px=300,
        x1_px=600,
        y1_px=360,
        image_width=1653,
        image_height=2339,
        page_rect_x0=0.0,
        page_rect_y0=0.0,
        page_rect_width=595.0,
        page_rect_height=842.0,
    )
    assert pdf_box.coord_space == "pdf_points"
    assert pdf_box.x0 == pytest.approx(595.0 * 200 / 1653, rel=1e-3)
    assert pdf_box.y0 == pytest.approx(842.0 * 300 / 2339, rel=1e-3)
    assert pdf_box.x1 == pytest.approx(595.0 * 600 / 1653, rel=1e-3)
    assert pdf_box.y1 == pytest.approx(842.0 * 360 / 2339, rel=1e-3)

    img_box = BoundingBox(200, 300, 600, 360, coord_space="image_pixels")
    with pytest.raises(ValueError, match="different spaces"):
        bbox_overlap_ratio(pdf_box, img_box)

    # Bounded DPI scales down huge pages so worker RAM is never blown
    assert compute_safe_render_dpi(595, 842, target_dpi=200, max_pixels=16_000_000) == 200
    assert compute_safe_render_dpi(5000, 5000, target_dpi=300, max_pixels=16_000_000) < 300


def test_rotated_scanned_page_coordinates_stay_within_display_rect(tmp_path):
    pdf_path = tmp_path / "rotated_scan.pdf"
    pdf_path.write_bytes(_make_scanned_pdf([[f"Cédula {FAKE_ID}"]], rotation=90))

    stub = StubOCRProvider({
        1: {"confidence": 0.90, "lines": [{"text": f"Cédula {FAKE_ID}", "x0_px": 200, "y0_px": 200}]}
    })
    engine = PDFEngine(ocr_provider=stub)
    extracted = engine.extract_document(str(pdf_path))
    regions = extracted["blocks"][0]["metadata"]["regions"]
    assert len(regions) == 2
    for r in regions:
        assert r["image_bbox"]["coord_space"] == "image_pixels"
        assert r["pdf_bbox"]["coord_space"] == "pdf_points"
        # Rotated A4 display rect is 842 x 595
        assert 0.0 <= r["pdf_bbox"]["x0"] < r["pdf_bbox"]["x1"] <= 842.0
        assert 0.0 <= r["pdf_bbox"]["y0"] < r["pdf_bbox"]["y1"] <= 595.0


# =====================================================================
# 8 & 9. Integration with GLiNER/Composite + Zero Duplicate Detections
# =====================================================================
def test_composite_gliner_integration_runs_once_and_preserves_ocr_metadata(tmp_path):
    pdf_path = tmp_path / "scanned_gliner.pdf"
    pdf_path.write_bytes(_make_scanned_pdf([[f"Comparece {FAKE_NAME} con cédula {FAKE_ID} y teléfono {FAKE_PHONE}"]]))

    stub_ocr = StubOCRProvider({
        1: {
            "confidence": 0.90,
            "lines": [{"text": f"Comparece {FAKE_NAME} con cédula {FAKE_ID} y teléfono {FAKE_PHONE}", "x0_px": 100, "y0_px": 200}],
        }
    })
    extracted = PDFEngine(ocr_provider=stub_ocr).extract_document(str(pdf_path))
    block_text = extracted["blocks"][0]["text"]
    name_start = block_text.index("Carlos Mendoza")
    name_end = name_start + len("Carlos Mendoza")

    sem_mock = MagicMock()
    sem_mock.is_ready = True
    sem_mock.detect_entities.return_value = [
        PIIEntity(
            category=EntityCategory.PERSON,
            original_text="Carlos Mendoza",
            start_char=name_start,
            end_char=name_end,
            confidence=DetectionConfidence.HIGH,
            context=block_text,
            page_or_section="1",
            validation_details="GLiNER bi-encoder span (score: 0.93)",
        )
    ]

    det_spy = MagicMock(wraps=HybridPIIDetector())
    composite = CompositePIIDetector(deterministic_detector=det_spy, semantic_detector=sem_mock)
    merged = composite.detect_entities(extracted["blocks"])
    enriched = enrich_entities_with_ocr_metadata(merged, extracted["blocks"])

    # Each detector ran strictly ONCE
    assert det_spy.detect_entities.call_count == 1
    assert sem_mock.detect_entities.call_count == 1

    # No duplicate PERSON or CEDULA entities
    persons = [e for e in enriched if e.category == EntityCategory.PERSON]
    cedulas = [e for e in enriched if e.category == EntityCategory.ECUADOR_CEDULA]
    assert len(persons) == 1
    assert len(cedulas) == 1
    assert persons[0].content_origin == ContentOrigin.OCR.value
    assert len(persons[0].bounding_boxes) >= 1


def test_mixed_single_page_deduplicates_native_header_and_ocr_body(tmp_path):
    """A scanned page with a digital header must produce ONE block and zero duplicate entities."""
    header = f"Referencia {FAKE_EMAIL}"
    pdf_path = tmp_path / "mixed_page.pdf"
    pdf_path.write_bytes(_make_single_mixed_page_pdf(header, [header, f"Cédula {FAKE_ID}"]))

    stub_ocr = StubOCRProvider({
        1: {
            "confidence": 0.90,
            "lines": [
                # Overlapping/duplicated header line at top of page (y0_px ~ 80 -> pdf y ~ 30-45)
                {"text": header, "x0_px": 160, "y0_px": 80, "h_px": 30},
                # Unique scanned body line lower on the page
                {"text": f"Cédula {FAKE_ID}", "x0_px": 160, "y0_px": 450, "h_px": 40},
            ],
        }
    })
    extracted = PDFEngine(ocr_provider=stub_ocr).extract_document(str(pdf_path))
    assert len(extracted["blocks"]) == 1  # Strictly one normalized block per page

    entities = enrich_entities_with_ocr_metadata(
        HybridPIIDetector().detect_entities(extracted["blocks"]),
        extracted["blocks"],
    )
    emails = [e for e in entities if e.category == EntityCategory.EMAIL]
    cedulas = [e for e in entities if e.category == EntityCategory.ECUADOR_CEDULA]
    assert len(emails) == 1  # No duplicate from native + OCR
    assert emails[0].content_origin == ContentOrigin.NATIVE_TEXT.value
    assert len(cedulas) == 1
    assert cedulas[0].content_origin == ContentOrigin.OCR.value


# =====================================================================
# 10. OCR engine errors & timeouts (isolated per page, zero PII in logs)
# =====================================================================
def test_ocr_timeout_and_error_do_not_halt_other_pages(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    pdf_path = tmp_path / "three_scans.pdf"
    pdf_path.write_bytes(
        _make_scanned_pdf([
            [f"Página 1 cédula {FAKE_ID}"],
            ["Página 2 que expira"],
            [f"Página 3 correo {FAKE_EMAIL}"],
        ])
    )

    stub = StubOCRProvider({
        1: {"confidence": 0.91, "lines": [{"text": f"Página 1 cédula {FAKE_ID}", "x0_px": 120, "y0_px": 200}]},
        2: {"error": "ocr_timeout"},
        3: {"confidence": 0.90, "lines": [{"text": f"Página 3 correo {FAKE_EMAIL}", "x0_px": 120, "y0_px": 200}]},
    })
    extracted = PDFEngine(ocr_provider=stub).extract_document(str(pdf_path))
    summary = extracted["ocr_summary"]

    assert summary["ocr_processed_pages"] == [1, 3]
    assert summary["ocr_error_pages"] == [2]
    assert summary["pages_requiring_manual_review"] == [2]
    assert [b["page_or_section"] for b in extracted["blocks"]] == ["1", "3"]

    # Never log recognized PII
    assert FAKE_ID not in caplog.text
    assert FAKE_EMAIL not in caplog.text


def test_tesseract_provider_handles_timeout_and_nonzero_exit(monkeypatch):
    provider = TesseractOCRProvider(binary_path="/usr/bin/tesseract", language="spa")
    monkeypatch.setattr(provider, "_query_languages", lambda: ["spa", "eng"])

    def _raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="tesseract", timeout=1)

    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    res_timeout = provider.recognize_image(
        image_bytes=b"fake-png",
        page_number=1,
        image_width=100,
        image_height=100,
        page_width_pts=595,
        page_height_pts=842,
        render_dpi=200,
        timeout_seconds=1.0,
    )
    assert res_timeout.error == "ocr_timeout"

    fake_proc = MagicMock(returncode=1, stdout=b"", stderr=b"error")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: fake_proc)
    res_err = provider.recognize_image(
        image_bytes=b"fake-png",
        page_number=1,
        image_width=100,
        image_height=100,
        page_width_pts=595,
        page_height_pts=842,
        render_dpi=200,
    )
    assert res_err.error == "ocr_engine_failed"


def test_tesseract_tsv_parser_and_paddle_provider_extensibility():
    sample_tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t100\t200\t120\t30\t95\tCédula\n"
        "5\t1\t1\t1\t1\t2\t230\t200\t180\t30\t91\t1710034065\n"
    )
    text, regions, avg_conf = TesseractOCRProvider.parse_tsv(
        sample_tsv,
        page_number=1,
        coord_transformer=lambda x0, y0, x1, y1: image_bbox_to_pdf_bbox(
            x0, y0, x1, y1, 1000, 1400, 0.0, 0.0, 595.0, 842.0
        ),
    )
    assert text == "Cédula 1710034065"
    assert len(regions) == 2
    assert avg_conf == pytest.approx(0.93, abs=0.001)
    assert regions[1].char_start == 7 and regions[1].char_end == 17
    assert regions[1].image_bbox.coord_space == "image_pixels"
    assert regions[1].pdf_bbox.coord_space == "pdf_points"

    # Factory caches providers to avoid repeated model/engine initialization
    clear_provider_cache()
    p1 = build_ocr_provider(engine="tesseract", language="spa")
    p2 = build_ocr_provider(engine="tesseract", language="spa")
    assert p1 is p2

    # PaddleOCR adapter is available as an optional concrete implementation
    paddle = PaddleOCRProvider(language="spa")
    assert paddle.name == "paddleocr"
    if not paddle.is_available():
        res = paddle.recognize_image(b"", 1, 100, 100, 595, 842, 200)
        assert res.error == "ocr_provider_unavailable"


# =====================================================================
# 11 & 12. Temp file cleanup, fail-closed security guard & API compatibility
# =====================================================================
def test_scanned_pdf_blocks_or_visually_redacts_and_keeps_temp_clean(client, caplog):
    caplog.set_level(logging.DEBUG)
    scanned_bytes = _make_scanned_pdf([[
        f"Titular {FAKE_NAME}",
        f"Cédula {FAKE_ID}",
        f"Teléfono {FAKE_PHONE}",
    ]])

    job_id, h = upload_ok(client, "escaneado.pdf", scanned_bytes)
    job_dir = use_cases.storage.get_job_dir(job_id)

    analyze_res = client.post(f"/api/v1/documents/{job_id}/analyze", headers=h)
    assert analyze_res.status_code == 200, analyze_res.text
    body = analyze_res.json()

    assert body["requires_visual_redaction"] is True
    assert body["ocr_summary"] is not None
    assert body["ocr_summary"]["scanned_or_visual_pages"] == [1]

    # Temp dir must NOT contain leaked PNG/TIFF/intermediate OCR files
    files_after_analyze = sorted(p.name for p in job_dir.iterdir())
    assert files_after_analyze == ["original.pdf"]

    anon_res = client.post(f"/api/v1/documents/{job_id}/anonymize", headers=h, json={"strategy": "REDACTION"})
    if HAS_TESSERACT and not body["visual_redaction_blocked"]:
        assert anon_res.status_code == 200, anon_res.text
        assert anon_res.json()["visual_redaction_applied"] is True
    else:
        assert anon_res.status_code == 422
        assert anon_res.json()["code"] == "visual_redaction_unsupported"
        assert client.get(f"/api/v1/documents/{job_id}/download", headers=h).status_code == 404

    # Cleanup removes everything
    assert client.delete(f"/api/v1/documents/{job_id}", headers=h).status_code == 204
    assert not job_dir.exists()

    # Zero PII in logs
    for secret in (FAKE_ID, FAKE_PHONE, FAKE_NAME):
        assert secret not in caplog.text


def test_pdf_engine_anonymize_defense_in_depth_refuses_scanned_pdf_without_coords(tmp_path):
    """Calling PDFEngine.anonymize on a scanned PDF with missing coordinates must refuse fail-closed."""
    in_pdf = tmp_path / "scan.pdf"
    out_pdf = tmp_path / "scan_out.pdf"
    in_pdf.write_bytes(_make_scanned_pdf([[f"Cédula {FAKE_ID}"]]))

    entity = PIIEntity(
        category=EntityCategory.ECUADOR_CEDULA,
        original_text=FAKE_ID,
        selected=True,
        content_origin=ContentOrigin.OCR.value,
        bounding_boxes=[],  # missing coords -> must fail closed!
    )
    passed, warnings = PDFEngine().anonymize(
        input_path=str(in_pdf),
        output_path=str(out_pdf),
        entities=[entity],
        strategy=AnonymizationStrategy.REDACTION,
        pseudonym_map={},
    )
    assert passed is False
    assert len(warnings) >= 1
    assert not out_pdf.exists()


def test_digital_pdf_and_docx_existing_flows_remain_fully_compatible(client):
    # Digital PDF full E2E
    pdf_job, pdf_h = upload_ok(client, "digital.pdf", make_pdf())
    pdf_analysis = client.post(f"/api/v1/documents/{pdf_job}/analyze", headers=pdf_h).json()
    assert pdf_analysis["visual_redaction_blocked"] is False
    assert pdf_analysis["ocr_summary"]["digital_pages"] == [1]
    assert client.post(f"/api/v1/documents/{pdf_job}/anonymize", headers=pdf_h, json={}).status_code == 200
    assert client.get(f"/api/v1/documents/{pdf_job}/download", headers=pdf_h).status_code == 200

    # DOCX full E2E
    docx_job, docx_h = upload_ok(client, "contrato.docx", make_docx())
    docx_analysis = client.post(f"/api/v1/documents/{docx_job}/analyze", headers=docx_h).json()
    assert docx_analysis["visual_redaction_blocked"] is False
    assert docx_analysis["ocr_summary"] is None
    assert client.post(f"/api/v1/documents/{docx_job}/anonymize", headers=docx_h, json={}).status_code == 200
    assert client.get(f"/api/v1/documents/{docx_job}/download", headers=docx_h).status_code == 200


# =====================================================================
# Real Tesseract End-to-End Tests (executed whenever `tesseract` binary is installed)
# =====================================================================
@pytest.mark.skipif(not HAS_TESSERACT, reason="tesseract binary not installed in current host environment")
def test_real_tesseract_e2e_scanned_spanish_pdf(client):
    """End-to-end real local Tesseract OCR through API -> isolated worker -> HybridPIIDetector."""
    scanned = _make_scanned_pdf([[
        "CONTRATO DE PRESTACION DE SERVICIOS",
        "Comparece el Dr. Carlos Mendoza",
        f"Cedula de identidad: {FAKE_ID}",
        f"Telefono de contacto: {FAKE_PHONE}",
    ]], dpi=200)

    job_id, h = upload_ok(client, "escaneado_real.pdf", scanned)
    res = client.post(f"/api/v1/documents/{job_id}/analyze", headers=h)
    assert res.status_code == 200, res.text
    body = res.json()

    assert body["requires_visual_redaction"] is True
    assert body["visual_redaction_blocked"] is False
    assert body["ocr_summary"]["engine"] == "tesseract"
    assert 1 in body["ocr_summary"]["ocr_processed_pages"]

    ents = body["entities"]
    cats = {e["category"] for e in ents}
    assert "ECUADOR_CEDULA" in cats
    assert "PHONE" in cats
    assert "PERSON" in cats
    assert any(e["category"] == "ECUADOR_CEDULA" and e["original_text"] == FAKE_ID for e in ents)
    assert any(e["category"] == "PERSON" and "Carlos Mendoza" in e["original_text"] for e in ents)

    for ent in ents:
        assert ent["content_origin"] == "ocr"
        assert ent["ocr_confidence"] is not None
        assert len(ent["bounding_boxes"]) >= 1
        assert ent["bounding_boxes"][0]["coord_space"] == "pdf_points"

    # Phase 2: clean scanned PDF now visually anonymizes irreversibly and passes verification!
    anon = client.post(f"/api/v1/documents/{job_id}/anonymize", headers=h, json={})
    assert anon.status_code == 200, anon.text
    anon_body = anon.json()
    assert anon_body["visual_redaction_applied"] is True
    assert anon_body["visually_redacted_pages"] == [1]


@pytest.mark.skipif(not HAS_TESSERACT, reason="tesseract binary not installed in current host environment")
def test_real_tesseract_mixed_pdf_end_to_end(client):
    """Mixed PDF with digital page 1, real scanned page 2, empty page 3, pre-existing OCR page 4."""
    job_id, h = upload_ok(client, "mixto_real.pdf", _make_mixed_pdf())
    res = client.post(f"/api/v1/documents/{job_id}/analyze", headers=h)
    assert res.status_code == 200, res.text
    body = res.json()
    summary = body["ocr_summary"]

    assert summary["digital_pages"] == [1]
    assert 2 in (summary["ocr_processed_pages"] + summary["ocr_low_confidence_pages"])
    assert summary["empty_pages"] == [3]
    assert summary["existing_ocr_pages"] == [4]
    assert summary["is_mixed_document"] is True
    assert body["requires_visual_redaction"] is True

    # Page 2 scanned PII recovered via real Tesseract
    p2_ents = [e for e in body["entities"] if e["page_or_section"] == "2"]
    assert any(e["category"] == "ECUADOR_CEDULA" and e["original_text"] == FAKE_ID for e in p2_ents)
    assert any(e["category"] == "PHONE" for e in p2_ents)
    assert any(e["category"] == "PERSON" for e in p2_ents)


# =====================================================================
# Audit Remediation Regression Tests (Priorities 1-5)
# =====================================================================
def _make_tiled_scan_pdf(horizontal: bool = True, n_strips: int = 75) -> bytes:
    """Reproduces BYPASS_TEST_1_TILED_SCAN: full-page scan split into thin strips."""
    src = pymupdf.open()
    sp = src.new_page(width=595, height=842)
    sp.insert_text((60, 140), f"Comparece {FAKE_NAME} cedula {FAKE_ID}", fontsize=16)
    pix = sp.get_pixmap(matrix=pymupdf.Matrix(200 / 72.0, 200 / 72.0), colorspace=pymupdf.csGRAY, alpha=False)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
    src.close()

    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    if horizontal:
        strip_h_px = arr.shape[0] // n_strips
        strip_h_pt = 842.0 / n_strips
        for i in range(n_strips):
            sub = np.ascontiguousarray(arr[i * strip_h_px : (i + 1) * strip_h_px, :])
            spix = pymupdf.Pixmap(pymupdf.csGRAY, sub.shape[1], sub.shape[0], sub.tobytes(), False)
            page.insert_image(pymupdf.Rect(0, i * strip_h_pt, 595, (i + 1) * strip_h_pt), stream=spix.tobytes("png"))
    else:
        strip_w_px = arr.shape[1] // n_strips
        strip_w_pt = 595.0 / n_strips
        for i in range(n_strips):
            sub = np.ascontiguousarray(arr[:, i * strip_w_px : (i + 1) * strip_w_px])
            spix = pymupdf.Pixmap(pymupdf.csGRAY, sub.shape[1], sub.shape[0], sub.tobytes(), False)
            page.insert_image(pymupdf.Rect(i * strip_w_pt, 0, (i + 1) * strip_w_pt, 842), stream=spix.tobytes("png"))
    data = doc.tobytes()
    doc.close()
    return data


def _make_small_cropped_scan_pdf() -> bytes:
    """Reproduces BYPASS_TEST_3_CROPPED_SCAN: small cropped scan (<5% page area) on textless page."""
    src = pymupdf.open()
    sp = src.new_page(width=595, height=842)
    sp.insert_text((60, 120), f"Cedula {FAKE_ID}", fontsize=16)
    pix = sp.get_pixmap(matrix=pymupdf.Matrix(200 / 72.0, 200 / 72.0), colorspace=pymupdf.csGRAY, alpha=False)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
    src.close()

    crop_arr = np.ascontiguousarray(arr[260:420, 140:860])
    cpix = pymupdf.Pixmap(pymupdf.csGRAY, crop_arr.shape[1], crop_arr.shape[0], crop_arr.tobytes(), False)
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    # 200x80 pts out of 595x842 = 3.2% of page area
    page.insert_image(pymupdf.Rect(50, 50, 250, 130), stream=cpix.tobytes("png"))
    data = doc.tobytes()
    doc.close()
    return data


@pytest.mark.parametrize("horizontal", [True, False])
def test_regression_bypass_1_tiled_scan_is_detected_and_blocked(client, tmp_path, horizontal):
    """BYPASS_TEST_1_TILED_SCAN (horizontal & vertical strips) must trigger OCR and never pass unredacted."""
    data = _make_tiled_scan_pdf(horizontal=horizontal, n_strips=75)
    p = tmp_path / "tiled.pdf"
    p.write_bytes(data)

    stub = StubOCRProvider({1: {"confidence": 0.90, "lines": [{"text": f"Cedula {FAKE_ID}"}]}})
    extracted = PDFEngine(ocr_provider=stub).extract_document(str(p))
    assert stub.calls == [1]
    assert extracted["ocr_summary"]["requires_visual_redaction"] is True
    assert extracted["ocr_summary"]["pages"][0]["classification"] == PageClassification.SCANNED.value

    # Direct PDFEngine.anonymize() without valid OCR coords must refuse fail-closed
    bad_ent = PIIEntity(category=EntityCategory.ECUADOR_CEDULA, original_text=FAKE_ID, selected=True, content_origin="ocr")
    ok, _ = PDFEngine().anonymize(str(p), str(tmp_path / "out.pdf"), [bad_ent], AnonymizationStrategy.REDACTION, {})
    assert ok is False

    # Full API: either visually redacts irreversibly (when OCR available) or blocks 422 (when OCR unavailable)
    job_id, h = upload_ok(client, "tiled.pdf", data)
    an = client.post(f"/api/v1/documents/{job_id}/analyze", headers=h).json()
    assert an["requires_visual_redaction"] is True
    anon = client.post(f"/api/v1/documents/{job_id}/anonymize", headers=h, json={})
    if HAS_TESSERACT and not an["visual_redaction_blocked"]:
        assert anon.status_code == 200 and anon.json()["visual_redaction_applied"] is True
    else:
        assert anon.status_code == 422 and anon.json()["code"] == "visual_redaction_unsupported"


def test_regression_bypass_3_small_cropped_scan_is_detected_and_blocked(client, tmp_path):
    """BYPASS_TEST_3_CROPPED_SCAN (<5% page area) must trigger OCR and never pass unredacted."""
    data = _make_small_cropped_scan_pdf()
    p = tmp_path / "cropped.pdf"
    p.write_bytes(data)

    stub = StubOCRProvider({1: {"confidence": 0.90, "lines": [{"text": f"Cedula {FAKE_ID}"}]}})
    extracted = PDFEngine(ocr_provider=stub).extract_document(str(p))
    assert stub.calls == [1]
    assert extracted["ocr_summary"]["requires_visual_redaction"] is True
    assert extracted["ocr_summary"]["pages"][0]["classification"] == PageClassification.SCANNED.value

    bad_ent = PIIEntity(category=EntityCategory.ECUADOR_CEDULA, original_text=FAKE_ID, selected=True, content_origin="ocr")
    ok, _ = PDFEngine().anonymize(str(p), str(tmp_path / "out.pdf"), [bad_ent], AnonymizationStrategy.REDACTION, {})
    assert ok is False

    job_id, h = upload_ok(client, "cropped.pdf", data)
    an = client.post(f"/api/v1/documents/{job_id}/analyze", headers=h).json()
    assert an["requires_visual_redaction"] is True
    anon = client.post(f"/api/v1/documents/{job_id}/anonymize", headers=h, json={})
    if HAS_TESSERACT and not an["visual_redaction_blocked"]:
        assert anon.status_code == 200 and anon.json()["visual_redaction_applied"] is True
    else:
        assert anon.status_code == 422 and anon.json()["code"] == "visual_redaction_unsupported"


def test_full_background_image_with_digital_text_is_mixed_and_blocked(client, tmp_path):
    """A page with a 100% raster background AND >60 chars of digital text must be MIXED and visually redacted or blocked."""
    doc = pymupdf.open()
    page = doc.new_page(width=842, height=595)
    bg_png = _render_text_as_png(["Certificado institucional fondo rasterizado"], width=842, height=595, dpi=150)
    page.insert_image(page.rect, stream=bg_png)
    page.insert_text(
        (80, 220),
        f"Texto digital superpuesto sobre fondo completo con titular {FAKE_NAME} y correo {FAKE_EMAIL} "
        "emitido para validacion documental institucional.",
        fontsize=12,
    )
    data = doc.tobytes()
    doc.close()

    p = tmp_path / "bg_full.pdf"
    p.write_bytes(data)
    stub = StubOCRProvider({1: {"confidence": 0.88, "lines": [{"text": f"Cedula {FAKE_ID}"}]}})
    extracted = PDFEngine(ocr_provider=stub).extract_document(str(p))
    assert extracted["ocr_summary"]["pages"][0]["classification"] == PageClassification.MIXED.value
    assert extracted["ocr_summary"]["requires_visual_redaction"] is True

    job_id, h = upload_ok(client, "bg_full.pdf", data)
    an = client.post(f"/api/v1/documents/{job_id}/analyze", headers=h).json()
    assert an["requires_visual_redaction"] is True
    anon = client.post(f"/api/v1/documents/{job_id}/anonymize", headers=h, json={})
    if HAS_TESSERACT and not an["visual_redaction_blocked"]:
        assert anon.status_code == 200 and anon.json()["visual_redaction_applied"] is True
    else:
        assert anon.status_code == 422


def test_overlapping_images_and_sparse_printed_scan_never_misclassified_empty(tmp_path):
    """Overlapping images compute exact union <= 1.0, and a single small line on white scan is NOT blank."""
    # Overlapping images on textless page
    doc = pymupdf.open()
    p1 = doc.new_page(width=595, height=842)
    png_a = _render_text_as_png([f"Cedula {FAKE_ID}"], dpi=150)
    p1.insert_image(pymupdf.Rect(0, 0, 595, 600), stream=png_a)
    p1.insert_image(pymupdf.Rect(0, 200, 595, 842), stream=png_a)

    # Sparse printed scan: single 9pt line on white A4
    src = pymupdf.open()
    sp = src.new_page(width=595, height=842)
    sp.insert_text((70, 120), f"CI {FAKE_ID}", fontsize=9)
    sparse_png = sp.get_pixmap(matrix=pymupdf.Matrix(200 / 72.0, 200 / 72.0), colorspace=pymupdf.csGRAY, alpha=False).tobytes("png")
    src.close()
    p2 = doc.new_page(width=595, height=842)
    p2.insert_image(p2.rect, stream=sparse_png)

    # Real blank white scan
    p3 = doc.new_page(width=595, height=842)
    p3.insert_image(p3.rect, stream=_make_blank_white_png())

    pdf_path = tmp_path / "overlap_sparse_blank.pdf"
    doc.save(str(pdf_path))
    doc.close()

    stub = StubOCRProvider({
        1: {"confidence": 0.90, "lines": [{"text": f"Cedula {FAKE_ID}"}]},
        2: {"confidence": 0.89, "lines": [{"text": f"CI {FAKE_ID}"}]},
    })
    extracted = PDFEngine(ocr_provider=stub).extract_document(str(pdf_path))
    assert stub.calls == [1, 2]  # Page 1 & sparse Page 2 OCR'd; blank Page 3 skipped
    assert extracted["ocr_summary"]["empty_pages"] == [3]
    assert extracted["ocr_summary"]["ocr_processed_pages"] == [1, 2]
    assert extracted["ocr_summary"]["requires_visual_redaction"] is True


def test_ocr_disabled_and_existing_ocr_layer_behavior(client, monkeypatch):
    from anondoc.config import AppConfig

    # 1. OCR disabled on scanned PDF MUST remain blocked (cannot verify without OCR!)
    monkeypatch.setattr(AppConfig, "ENABLE_OCR", False)
    job1, h1 = upload_ok(client, "scan_disabled.pdf", _make_scanned_pdf([[f"Cedula {FAKE_ID}"]]))
    an1 = client.post(f"/api/v1/documents/{job1}/analyze", headers=h1).json()
    assert an1["visual_redaction_blocked"] is True
    assert an1["status"] == "REVIEW_REQUIRED"
    assert an1["ocr_summary"]["ocr_required_unavailable_pages"] == [1]
    res1 = client.post(f"/api/v1/documents/{job1}/anonymize", headers=h1, json={})
    assert res1.status_code == 422 and res1.json()["code"] == "visual_redaction_unsupported"

    # 2. Pre-existing OCR layer on scanned PDF: detected as existing_ocr & requires visual redaction
    monkeypatch.setattr(AppConfig, "ENABLE_OCR", True)
    doc = pymupdf.open()
    p = doc.new_page(width=595, height=842)
    p.insert_image(p.rect, stream=_render_text_as_png([f"Cedula {FAKE_ID}"]))
    p.insert_text((60, 100), f"Capa OCR previa con cedula {FAKE_ID} y correo {FAKE_EMAIL}", fontsize=12, render_mode=3)
    data2 = doc.tobytes()
    doc.close()

    job2, h2 = upload_ok(client, "existing_ocr.pdf", data2)
    an2 = client.post(f"/api/v1/documents/{job2}/analyze", headers=h2).json()
    assert an2["requires_visual_redaction"] is True
    assert an2["ocr_summary"]["existing_ocr_pages"] == [1]
    res2 = client.post(f"/api/v1/documents/{job2}/anonymize", headers=h2, json={})
    if HAS_TESSERACT:
        assert res2.status_code == 200 and res2.json()["visual_redaction_applied"] is True
    else:
        assert res2.status_code == 422


def test_mixed_pdf_preserves_unanalyzed_image_warning_on_digital_pages(client):
    """Priority 4: digital page with embedded photo must retain unanalyzed-image warning even when other pages use OCR."""
    doc = pymupdf.open()
    # Page 1: Digital text + small embedded photo (10% area -> stays DIGITAL)
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text(
        (50, 80),
        f"Informe digital completo elaborado por {FAKE_NAME} con correo {FAKE_EMAIL} y referencia administrativa "
        "que contiene suficiente texto digital para mantenerse como pagina digital con foto incrustada.",
        fontsize=11,
    )
    small_photo = _make_noisy_unreadable_png(width=200, height=200, seed=9)
    p1.insert_image(pymupdf.Rect(50, 200, 180, 330), stream=small_photo)

    # Page 2: Pure scanned page
    p2 = doc.new_page(width=595, height=842)
    p2.insert_image(p2.rect, stream=_render_text_as_png([f"Cedula {FAKE_ID}"]))

    data = doc.tobytes()
    doc.close()

    job_id, h = upload_ok(client, "mixto_con_foto.pdf", data)
    an = client.post(f"/api/v1/documents/{job_id}/analyze", headers=h).json()
    summary = an["ocr_summary"]
    assert summary["digital_pages"] == [1]
    assert summary["digital_pages_with_images"] == [1]
    assert summary["pages"][0]["has_unanalyzed_images"] is True
    assert any("imágenes incrustadas" in lim and "no se analiza" in lim for lim in an["limitations"])


def test_inspector_differentiated_image_pixel_limits_and_shared_xref_dedup(tmp_path, monkeypatch):
    """Priority 1: enforces per-image, per-page and per-doc limits while deduplicating shared XObjects."""
    from anondoc.config import AppConfig
    from anondoc.infrastructure.security.inspector import DocumentRejected, inspect_pdf

    # Create a 300x300 = 90,000 px PNG
    pix = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 300, 300), False)
    pix.clear_with(200)
    png_90k = pix.tobytes("png")

    # 1. Per-image bomb rejected when exceeding MAX_IMAGE_PIXELS_PER_IMAGE
    p_bomb = tmp_path / "bomb.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_image(page.rect, stream=png_90k)
    doc.save(str(p_bomb))
    doc.close()

    monkeypatch.setattr(AppConfig, "MAX_IMAGE_PIXELS_PER_IMAGE", 50_000)
    with pytest.raises(DocumentRejected) as exc:
        inspect_pdf(str(p_bomb))
    assert exc.value.code == "pdf_images_too_large"

    # 2. Per-page limit enforced across distinct images on one page
    monkeypatch.setattr(AppConfig, "MAX_IMAGE_PIXELS_PER_IMAGE", 100_000)
    monkeypatch.setattr(AppConfig, "MAX_IMAGE_PIXELS_PER_PAGE", 150_000)
    p_page = tmp_path / "two_imgs.pdf"
    doc2 = pymupdf.open()
    pg = doc2.new_page()
    pg.insert_image(pymupdf.Rect(0, 0, 200, 200), stream=png_90k)
    pix2 = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 300, 300), False)
    pix2.clear_with(180)
    pg.insert_image(pymupdf.Rect(210, 0, 410, 200), stream=pix2.tobytes("png"))
    doc2.save(str(p_page))
    doc2.close()
    with pytest.raises(DocumentRejected) as exc2:
        inspect_pdf(str(p_page))
    assert exc2.value.code == "pdf_images_too_large"

    # 3. Shared XObject reused across 5 pages is counted ONCE in document pixel total
    monkeypatch.setattr(AppConfig, "MAX_IMAGE_PIXELS_PER_PAGE", 200_000)
    monkeypatch.setattr(AppConfig, "MAX_IMAGE_PIXELS", 120_000)  # < 5*90k, > 1*90k
    p_shared = tmp_path / "shared_xref.pdf"
    doc3 = pymupdf.open()
    pg0 = doc3.new_page()
    xref = pg0.insert_image(pymupdf.Rect(10, 10, 100, 100), stream=png_90k)
    for _ in range(4):
        pgi = doc3.new_page()
        pgi.insert_image(pymupdf.Rect(10, 10, 100, 100), xref=xref)
    doc3.save(str(p_shared))
    doc3.close()
    info = inspect_pdf(str(p_shared))
    assert info["pages"] == 5


def test_batched_worker_extraction_and_compact_json_output(client, monkeypatch):
    """Priority 3: multi-page PDFs split cleanly across worker batches and produce compact regions."""
    from anondoc.config import AppConfig

    monkeypatch.setattr(AppConfig, "OCR_BATCH_PAGES", 2)
    data = make_pdf(f"Titular {FAKE_NAME} cedula {FAKE_ID}", pages=5)
    job_id, h = upload_ok(client, "five_pages.pdf", data)
    an = client.post(f"/api/v1/documents/{job_id}/analyze", headers=h)
    assert an.status_code == 200, an.text
    body = an.json()
    assert body["ocr_summary"]["total_pages"] == 5
    assert body["ocr_summary"]["digital_pages"] == [1, 2, 3, 4, 5]
    assert body["total_entities"] >= 5

    # Compact region serialization omits image_bbox/text while preserving pdf_bbox
    from anondoc.domain.entities import ExtractedRegion
    reg = ExtractedRegion(
        text=FAKE_ID,
        page_number=1,
        origin=ContentOrigin.OCR,
        pdf_bbox=BoundingBox(10, 20, 90, 35, "pdf_points"),
        image_bbox=BoundingBox(30, 60, 270, 105, "image_pixels"),
        confidence=0.92,
        char_start=0,
        char_end=10,
        line_index=0,
    )
    compact = reg.to_dict(compact=True)
    assert "image_bbox" not in compact and "text" not in compact
    assert compact["pdf_bbox"]["coord_space"] == "pdf_points"


def test_unrotate_image_bbox_all_angles():
    """Priority 5: inverse coordinate mapping for 90/180/270-degree OSD rotations."""
    w, h = 1000, 2000
    # Original box (100, 200, 300, 250) rotated 90 CW -> x' in [h-250, h-200]=[1750,1800], y' in [100,300]
    assert unrotate_image_bbox(1750, 100, 1800, 300, 90, w, h) == (100, 200, 300, 250)
    # Rotated 180 -> x' in [700, 900], y' in [1750, 1800]
    assert unrotate_image_bbox(700, 1750, 900, 1800, 180, w, h) == (100, 200, 300, 250)
    # Rotated 270 CW (90 CCW) -> x' in [200, 250], y' in [w-300, w-100]=[700, 900]
    assert unrotate_image_bbox(200, 700, 250, 900, 270, w, h) == (100, 200, 300, 250)


@pytest.mark.skipif(not HAS_TESSERACT, reason="tesseract binary not installed in current host environment")
def test_real_tesseract_osd_recovers_sideways_270_scan(tmp_path):
    """Priority 5: real Tesseract OSD recovers text & exact pdf_points bbox on a sideways 270-degree scan."""
    src = pymupdf.open()
    sp = src.new_page(width=842, height=595)
    sp.insert_text((90, 140), "CONTRATO DE SERVICIOS PROFESIONALES", fontsize=16)
    sp.insert_text((90, 180), f"Comparece {FAKE_NAME}", fontsize=16)
    sp.insert_text((90, 220), f"Cedula de identidad: {FAKE_ID}", fontsize=16)
    sp.insert_text((90, 260), f"Telefono de contacto: {FAKE_PHONE}", fontsize=16)
    png = sp.get_pixmap(matrix=pymupdf.Matrix(200 / 72.0, 200 / 72.0), colorspace=pymupdf.csGRAY, alpha=False).tobytes("png")
    src.close()

    doc = pymupdf.open()
    p = doc.new_page(width=595, height=842)
    p.set_rotation(270)
    p.insert_image(p.rect, stream=png, rotate=0)
    pdf_path = tmp_path / "rot270_scan.pdf"
    doc.save(str(pdf_path))
    doc.close()

    extracted = PDFEngine().extract_document(str(pdf_path))
    ents = enrich_entities_with_ocr_metadata(
        HybridPIIDetector().detect_entities(extracted["blocks"]),
        extracted["blocks"],
    )
    ced = next((e for e in ents if e.category == EntityCategory.ECUADOR_CEDULA and e.original_text == FAKE_ID), None)
    assert ced is not None, f"OSD should recover cédula on 270-degree sideways scan; blocks={extracted['blocks']}"
    assert len(ced.bounding_boxes) >= 1
    b = ced.bounding_boxes[0]
    assert b["coord_space"] == "pdf_points"
    assert 0.0 <= b["x0"] < b["x1"] <= 842.0
    assert 0.0 <= b["y0"] < b["y1"] <= 595.0
