"""
Phase 2 Test Suite — Irreversible Visual Redaction, Clean-Room PDF Reconstruction,
and Independent Post-Redaction Verification.

All synthetic fixtures use strictly fictitious test data.
Covers every mandatory scenario in Phase 2 Section 4:
- Fully scanned PDF (critical irreversibility & forensic recovery check)
- Mixed PDF (clean digital + scanned + empty; mixed with unanalyzed digital images blocked)
- Multiple entities on the same page
- Entities near page edges
- Rotated pages (90, 180, 270 degrees)
- Non-zero CropBox & page formats (A4, Letter, Legal, Landscape)
- Invalid / incomplete / out-of-bounds OCR coordinates
- Low-confidence & unreadable pages (REVIEW_REQUIRED blocking)
- Disabled OCR
- Pre-existing OCR layer (invisible text + source image both destroyed)
- Full-page raster background, overlapping images, tiled horizontal strips
- Errors during rasterization, redaction, reconstruction, and verification (fail-closed & temp cleanup)
- Forensic recovery attempts (text layers, image stream hashes, annotations, attachments, metadata)
"""
import hashlib
import logging
import shutil
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import numpy as np
import pymupdf
import pytest

from anondoc.application.use_cases import enrich_entities_with_ocr_metadata
from anondoc.domain.entities import (
    AnonymizationStrategy,
    BoundingBox,
    ContentOrigin,
    EntityCategory,
    ExtractedRegion,
    OCRResult,
    PIIEntity,
)
from anondoc.domain.interfaces import IOCRProvider
from anondoc.infrastructure.anonymization.visual_redactor import (
    VisualPDFRedactor,
    VisualRedactionReport,
    VisualRedactionVerifier,
)
from anondoc.infrastructure.detection.pii_detector import HybridPIIDetector
from anondoc.infrastructure.engines.pdf_engine import PDFEngine
from anondoc.infrastructure.ocr.coordinates import pdf_bbox_to_image_bbox, validate_pdf_bbox
from anondoc.infrastructure.ocr.tesseract_provider import TesseractOCRProvider
from anondoc.presentation.api.routes import use_cases

from conftest import FAKE_EMAIL, FAKE_ID, upload_ok

FAKE_NAME = "Dr. Carlos Mendoza"
FAKE_PHONE = "+593987654321"
FAKE_PLATE = "PBN-4567"
HAS_TESSERACT = shutil.which("tesseract") is not None


# ------------------------------------------------------------------ helpers
def _render_vector_to_scan_pdf(
    lines: List[tuple],  # list of (x, y, text, fontsize)
    width: float = 595,
    height: float = 842,
    dpi: int = 200,
    rotation: int = 0,
    cropbox: Optional[tuple] = None,
    add_attachment: bool = False,
    add_metadata: bool = False,
    add_annot: bool = False,
    add_invisible_ocr_layer: bool = False,
) -> tuple:
    """
    Creates a synthetic scanned PDF with known ground-truth display coordinates for every line.
    Returns (pdf_bytes, source_image_hashes, gt_boxes_by_text).
    """
    src = pymupdf.open()
    vp = src.new_page(width=width, height=height)
    for x, y, text, fs in lines:
        vp.insert_text((x, y), text, fontsize=fs, fontname="helv")
    if cropbox is not None:
        vp.set_cropbox(pymupdf.Rect(*cropbox))
    if rotation:
        vp.set_rotation(rotation)
    src_bytes = src.tobytes()
    src.close()

    # Reopen to read canonical display-space ground truth and rasterize
    v2 = pymupdf.open(stream=src_bytes, filetype="pdf")
    vp2 = v2[0]
    gt_boxes = {}
    for _, _, text, _ in lines:
        for token in (FAKE_ID, FAKE_PHONE, FAKE_PLATE, "Carlos Mendoza"):
            if token in text:
                rects = vp2.search_for(token)
                if rects:
                    gt_boxes[token] = {
                        "x0": rects[0].x0,
                        "y0": rects[0].y0,
                        "x1": rects[0].x1,
                        "y1": rects[0].y1,
                        "coord_space": "pdf_points",
                        "page": 1,
                    }
    pix = vp2.get_pixmap(matrix=pymupdf.Matrix(dpi / 72.0, dpi / 72.0), colorspace=pymupdf.csRGB, alpha=False)
    png = pix.tobytes("png")
    v2.close()

    scan = pymupdf.open()
    sp = scan.new_page(width=width, height=height)
    if cropbox is not None:
        sp.set_cropbox(pymupdf.Rect(*cropbox))
    if rotation:
        sp.set_rotation(rotation)
    sp.insert_image(sp.rect, stream=png)
    if add_invisible_ocr_layer:
        for x, y, text, fs in lines:
            sp.insert_text((x, y), text, fontsize=fs, render_mode=3)
    if add_annot:
        sp.add_text_annot((40, 40), f"Nota secreta {FAKE_ID}")
    if add_attachment:
        scan.embfile_add("secreto.txt", f"adjunto {FAKE_ID}".encode())
    if add_metadata:
        scan.set_metadata({"author": FAKE_NAME, "subject": FAKE_ID})

    pdf_bytes = scan.tobytes()
    # Record real embedded image stream SHA-256 hashes from saved PDF
    chk = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    hashes = set()
    for img in chk[0].get_images(full=False):
        raw = chk.extract_image(img[0])["image"]
        hashes.add(hashlib.sha256(raw).hexdigest())
    chk.close()
    scan.close()
    return pdf_bytes, hashes, gt_boxes


class PixelAwareStubOCR(IOCRProvider):
    """
    Local test double that inspects the ACTUAL rendered pixels inside expected boxes:
    returns the secret text ONLY if the pixels at its location are NOT masked black!
    Allows testing true pixel irreversibility & verifier leak detection even without Tesseract binary.
    """

    def __init__(self, expected_tokens: dict, available: bool = True, fail_verify: bool = False):
        # expected_tokens: page_num -> list of (token_text, pdf_box_dict, page_w, page_h)
        self.expected_tokens = expected_tokens
        self._available = available
        self.fail_verify = fail_verify

    @property
    def name(self) -> str:
        return "pixel_stub"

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
        if self.fail_verify:
            return OCRResult(page_number=page_number, engine=self.name, error="ocr_timeout")

        pix = pymupdf.Pixmap(image_bytes)
        arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
        visible_words: List[str] = []
        regions: List[ExtractedRegion] = []
        cursor = 0

        for idx, (tok, box_dict, pw, ph) in enumerate(self.expected_tokens.get(page_number, [])):
            box = BoundingBox(box_dict["x0"], box_dict["y0"], box_dict["x1"], box_dict["y1"], "pdf_points")
            px0, py0, px1, py1 = pdf_bbox_to_image_bbox(box, pix.width, pix.height, 0.0, 0.0, pw, ph, margin_pts=0.0)
            patch = arr[py0:py1, px0:px1, 0]
            # If region was overwritten with solid black mask (all <= 10), text is NO LONGER legible!
            if patch.size > 0 and int(patch.max()) > 15:
                if visible_words:
                    cursor += 1
                start = cursor
                visible_words.append(tok)
                cursor += len(tok)
                regions.append(
                    ExtractedRegion(
                        text=tok,
                        page_number=page_number,
                        origin=ContentOrigin.OCR,
                        pdf_bbox=box,
                        image_bbox=BoundingBox(px0, py0, px1, py1, "image_pixels"),
                        confidence=0.95,
                        char_start=start,
                        char_end=cursor,
                        line_index=idx,
                    )
                )

        return OCRResult(
            page_number=page_number,
            text="\n".join(visible_words),
            regions=regions,
            average_confidence=0.95 if regions else None,
            engine=self.name,
            language=language,
            render_dpi=render_dpi,
            image_width=pix.width,
            image_height=pix.height,
            page_width_pts=page_width_pts,
            page_height_pts=page_height_pts,
        )


def _forensic_inspect_output(out_pdf_path: Path, source_hashes: set, protected_values: List[str], visual_pages: List[int]):
    """Verifies that NO text layers, original images, annotations, attachments, metadata or raw bytes leak PII."""
    raw_bytes = out_pdf_path.read_bytes()
    for val in protected_values:
        assert val.encode("utf-8") not in raw_bytes, "Protected value leaked in raw PDF bytes"

    doc = pymupdf.open(str(out_pdf_path))
    try:
        assert doc.embfile_count() == 0
        meta_str = " ".join(str(v) for v in (doc.metadata or {}).values()).lower()
        for val in protected_values:
            assert val.lower() not in meta_str

        for idx, page in enumerate(doc):
            pno = idx + 1
            assert not list(page.annots() or [])
            assert not list(page.widgets() or [])
            if pno in visual_pages:
                assert page.get_text("text").strip() == "", f"Residual text layer found on visual page {pno}"
                imgs = page.get_images(full=False)
                assert len(imgs) == 1, f"Expected single reconstructed raster on page {pno}, got {len(imgs)}"
                digest = hashlib.sha256(doc.extract_image(imgs[0][0])["image"]).hexdigest()
                assert digest not in source_hashes, f"Original unredacted image hash preserved on page {pno}!"
    finally:
        doc.close()


# =====================================================================
# 1. Coordinate conversion & validation unit tests
# =====================================================================
def test_pdf_bbox_validation_and_clamping_near_edges():
    # Edge box near (0, 0) with conservative margin stays strictly inside [0..w]x[0..h]
    box = validate_pdf_bbox(
        {"x0": 2.0, "y0": 1.0, "x1": 60.0, "y1": 15.0, "coord_space": "pdf_points"},
        0.0, 0.0, 595.0, 842.0,
    )
    assert box is not None
    px0, py0, px1, py1 = pdf_bbox_to_image_bbox(box, 1653, 2339, 0.0, 0.0, 595.0, 842.0, margin_pts=4.0)
    assert px0 == 0 and py0 == 0 and 0 < px1 <= 1653 and 0 < py1 <= 2339

    # Corrupt / wrong-space / out-of-bounds boxes are strictly rejected
    assert validate_pdf_bbox({"x0": 0, "y0": 0, "x1": 50, "y1": 20, "coord_space": "image_pixels"}, 0, 0, 595, 842) is None
    assert validate_pdf_bbox({"x0": 100, "y0": 100, "x1": 50, "y1": 120, "coord_space": "pdf_points"}, 0, 0, 595, 842) is None
    assert validate_pdf_bbox({"x0": 700, "y0": 100, "x1": 800, "y1": 120, "coord_space": "pdf_points"}, 0, 0, 595, 842) is None
    assert validate_pdf_bbox({"x0": float("nan"), "y0": 10, "x1": 50, "y1": 20, "coord_space": "pdf_points"}, 0, 0, 595, 842) is None


# =====================================================================
# 2. CRITICAL TEST: Fully scanned PDF, multiple entities, forensic check
# =====================================================================
def test_critical_scanned_pdf_irreversible_pixel_redaction_and_forensics(tmp_path):
    pdf_bytes, src_hashes, gt = _render_vector_to_scan_pdf(
        lines=[
            (60, 100, f"Comparece {FAKE_NAME}", 15),
            (60, 140, f"Cedula: {FAKE_ID}", 15),
            (60, 180, f"Telefono: {FAKE_PHONE}", 15),
            (60, 220, f"Placa: {FAKE_PLATE}", 15),
        ],
        add_attachment=True,
        add_metadata=True,
        add_annot=True,
    )
    in_pdf = tmp_path / "scanned_multi.pdf"
    out_pdf = tmp_path / "scanned_multi_anon.pdf"
    in_pdf.write_bytes(pdf_bytes)

    stub = PixelAwareStubOCR({
        1: [
            ("Carlos Mendoza", gt["Carlos Mendoza"], 595.0, 842.0),
            (FAKE_ID, gt[FAKE_ID], 595.0, 842.0),
            (FAKE_PHONE, gt[FAKE_PHONE], 595.0, 842.0),
            (FAKE_PLATE, gt[FAKE_PLATE], 595.0, 842.0),
        ]
    })
    entities = [
        PIIEntity(category=EntityCategory.PERSON, original_text="Carlos Mendoza", page_or_section="1",
                  content_origin="ocr", bounding_boxes=[gt["Carlos Mendoza"]]),
        PIIEntity(category=EntityCategory.ECUADOR_CEDULA, original_text=FAKE_ID, page_or_section="1",
                  content_origin="ocr", bounding_boxes=[gt[FAKE_ID]]),
        PIIEntity(category=EntityCategory.PHONE, original_text=FAKE_PHONE, page_or_section="1",
                  content_origin="ocr", bounding_boxes=[gt[FAKE_PHONE]]),
        PIIEntity(category=EntityCategory.VEHICLE_PLATE, original_text=FAKE_PLATE, page_or_section="1",
                  content_origin="ocr", bounding_boxes=[gt[FAKE_PLATE]]),
    ]

    engine = PDFEngine(ocr_provider=stub)
    passed, warnings = engine.anonymize(
        input_path=str(in_pdf),
        output_path=str(out_pdf),
        entities=entities,
        strategy=AnonymizationStrategy.REDACTION,
        pseudonym_map={},
    )
    assert passed is True, warnings
    assert out_pdf.exists()
    assert engine.last_anonymize_details["visual_redaction_applied"] is True
    assert engine.last_anonymize_details["visually_redacted_pages"] == [1]
    assert engine.last_anonymize_details["verification_details"]["regions_pixel_verified"] == 4

    _forensic_inspect_output(out_pdf, src_hashes, ["Carlos Mendoza", FAKE_ID, FAKE_PHONE, FAKE_PLATE], [1])


# =====================================================================
# 3. Entities near page edges, CropBox & page formats (A4/Letter/Legal/Landscape)
# =====================================================================
@pytest.mark.parametrize(
    "label,width,height,cropbox,lines",
    [
        ("edge_top_left_bottom_right", 595, 842, None, [
            (6, 20, f"CI {FAKE_ID}", 12),
            (410, 830, f"Telf {FAKE_PHONE}", 12),
        ]),
        ("letter_format", 612, 792, None, [(70, 120, f"Cedula {FAKE_ID}", 14)]),
        ("legal_format", 612, 1008, None, [(70, 900, f"Cedula {FAKE_ID}", 14)]),
        ("landscape_format", 842, 595, None, [(600, 500, f"Cedula {FAKE_ID}", 14)]),
        ("nonzero_cropbox", 595, 842, (40, 50, 555, 792), [(100, 160, f"Cedula {FAKE_ID}", 14)]),
    ],
)
def test_visual_redaction_formats_cropbox_and_edges(tmp_path, label, width, height, cropbox, lines):
    pdf_bytes, src_hashes, gt = _render_vector_to_scan_pdf(lines=lines, width=width, height=height, cropbox=cropbox)
    in_pdf = tmp_path / f"{label}.pdf"
    out_pdf = tmp_path / f"{label}_anon.pdf"
    in_pdf.write_bytes(pdf_bytes)

    expected_w = (cropbox[2] - cropbox[0]) if cropbox else width
    expected_h = (cropbox[3] - cropbox[1]) if cropbox else height

    # PyMuPDF's page.rect already normalizes CropBox display space to (0, 0, w, h).
    stub_tokens = []
    entities = []
    for tok, box in gt.items():
        stub_tokens.append((tok, box, expected_w, expected_h))
        cat = EntityCategory.ECUADOR_CEDULA if tok == FAKE_ID else EntityCategory.PHONE
        entities.append(PIIEntity(category=cat, original_text=tok, page_or_section="1",
                                  content_origin="ocr", bounding_boxes=[box]))

    provider = TesseractOCRProvider(language="spa") if (HAS_TESSERACT and label == "nonzero_cropbox") else PixelAwareStubOCR({1: stub_tokens})
    engine = PDFEngine(ocr_provider=provider)
    passed, warnings = engine.anonymize(str(in_pdf), str(out_pdf), entities, AnonymizationStrategy.REDACTION, {})
    assert passed is True, f"{label}: {warnings}"

    # Verify output preserves visible dimensions
    out_doc = pymupdf.open(str(out_pdf))
    assert abs(out_doc[0].rect.width - expected_w) < 1.0
    assert abs(out_doc[0].rect.height - expected_h) < 1.0
    out_doc.close()
    _forensic_inspect_output(out_pdf, src_hashes, list(gt.keys()), [1])


# =====================================================================
# 4. Mixed PDF (clean digital + scanned -> succeeds; mixed + unanalyzed image -> blocked)
# =====================================================================
def test_mixed_pdf_clean_digital_and_scanned_redacts_both_layers(tmp_path):
    scan_bytes, src_hashes, gt = _render_vector_to_scan_pdf([(60, 120, f"Cedula {FAKE_ID}", 15)])
    scan_doc = pymupdf.open(stream=scan_bytes, filetype="pdf")

    mixed = pymupdf.open()
    p1 = mixed.new_page(width=595, height=842)
    p1.insert_text((60, 100), f"Pagina digital correo {FAKE_EMAIL}", fontsize=13)
    mixed.insert_pdf(scan_doc, from_page=0, to_page=0)  # Page 2: scanned
    mixed.new_page(width=595, height=842)  # Page 3: empty
    scan_doc.close()

    in_pdf = tmp_path / "mixed_clean.pdf"
    out_pdf = tmp_path / "mixed_clean_anon.pdf"
    mixed.save(str(in_pdf))
    mixed.close()

    box_p2 = dict(gt[FAKE_ID], page=2)
    entities = [
        PIIEntity(category=EntityCategory.EMAIL, original_text=FAKE_EMAIL, page_or_section="1", content_origin="native_text"),
        PIIEntity(category=EntityCategory.ECUADOR_CEDULA, original_text=FAKE_ID, page_or_section="2",
                  content_origin="ocr", bounding_boxes=[box_p2]),
    ]
    stub = PixelAwareStubOCR({2: [(FAKE_ID, box_p2, 595.0, 842.0)]})
    engine = PDFEngine(ocr_provider=stub)
    passed, warnings = engine.anonymize(str(in_pdf), str(out_pdf), entities, AnonymizationStrategy.REDACTION, {})
    assert passed is True, warnings
    assert engine.last_anonymize_details["visually_redacted_pages"] == [2]

    # Page 1 remains clean redacted vector PDF, Page 2 is reconstructed raster with zero text layer
    out_doc = pymupdf.open(str(out_pdf))
    assert FAKE_EMAIL not in out_doc[0].get_text("text")
    assert "[EMAIL_ANONIMIZADO]" in out_doc[0].get_text("text")
    assert out_doc[1].get_text("text").strip() == ""
    assert out_doc[2].get_text("text").strip() == ""
    out_doc.close()
    _forensic_inspect_output(out_pdf, src_hashes, [FAKE_EMAIL, FAKE_ID], [2])


def test_mixed_pdf_with_unanalyzed_embedded_image_on_digital_page_is_blocked(client, tmp_path):
    """Section 3.B: mixed PDF with unanalyzed photo on a digital page MUST be blocked fail-closed."""
    scan_bytes, _, _ = _render_vector_to_scan_pdf([(60, 120, f"Cedula {FAKE_ID}", 15)])
    scan_doc = pymupdf.open(stream=scan_bytes, filetype="pdf")

    mixed = pymupdf.open()
    p1 = mixed.new_page(width=595, height=842)
    p1.insert_text(
        (50, 80),
        f"Pagina digital con texto completo suficiente para ser digital y foto incrustada no analizada correo {FAKE_EMAIL}.",
        fontsize=11,
    )
    rng = np.random.default_rng(11)
    photo = rng.integers(50, 200, size=(180, 180), dtype=np.uint8)
    p1.insert_image(pymupdf.Rect(50, 200, 170, 320), stream=pymupdf.Pixmap(pymupdf.csGRAY, 180, 180, photo.tobytes(), False).tobytes("png"))
    mixed.insert_pdf(scan_doc, from_page=0, to_page=0)
    scan_doc.close()
    data = mixed.tobytes()
    mixed.close()

    job_id, h = upload_ok(client, "mixto_foto.pdf", data)
    an = client.post(f"/api/v1/documents/{job_id}/analyze", headers=h).json()
    assert an["status"] == "REVIEW_REQUIRED"
    assert an["visual_redaction_blocked"] is True
    assert an["review_required"] is True
    assert any("imágenes incrustadas" in r for r in an["review_required_reasons"])

    anon = client.post(f"/api/v1/documents/{job_id}/anonymize", headers=h, json={})
    assert anon.status_code == 422
    assert anon.json()["code"] == "visual_redaction_unsupported"
    assert client.get(f"/api/v1/documents/{job_id}/download", headers=h).status_code == 404


# =====================================================================
# 5. Pre-existing OCR layer, invalid coordinates, fail-closed errors & verifier detection
# =====================================================================
def test_preexisting_ocr_layer_destroys_both_pixels_and_hidden_text_layer(tmp_path):
    pdf_bytes, src_hashes, gt = _render_vector_to_scan_pdf(
        lines=[(60, 120, f"Capa OCR previa cedula {FAKE_ID}", 14)],
        add_invisible_ocr_layer=True,
    )
    in_pdf = tmp_path / "existing_ocr.pdf"
    out_pdf = tmp_path / "existing_ocr_anon.pdf"
    in_pdf.write_bytes(pdf_bytes)

    ent = PIIEntity(category=EntityCategory.ECUADOR_CEDULA, original_text=FAKE_ID, page_or_section="1",
                    content_origin="ocr", bounding_boxes=[gt[FAKE_ID]])
    engine = PDFEngine(ocr_provider=PixelAwareStubOCR({1: [(FAKE_ID, gt[FAKE_ID], 595.0, 842.0)]}))
    passed, warnings = engine.anonymize(str(in_pdf), str(out_pdf), [ent], AnonymizationStrategy.REDACTION, {})
    assert passed is True, warnings
    _forensic_inspect_output(out_pdf, src_hashes, [FAKE_ID], [1])


@pytest.mark.parametrize(
    "bad_boxes",
    [
        [],  # missing coords on scanned page
        [{"x0": 10, "y0": 10, "x1": 80, "y1": 30, "coord_space": "image_pixels", "page": 1}],  # wrong space
        [{"x0": 900, "y0": 10, "x1": 950, "y1": 30, "coord_space": "pdf_points", "page": 1}],  # outside page
        [{"x0": 10, "y0": 10, "x1": 80, "y1": 30, "coord_space": "pdf_points", "page": 99}],  # bad page
    ],
)
def test_invalid_or_incomplete_ocr_coordinates_fail_closed(tmp_path, bad_boxes):
    pdf_bytes, _, _ = _render_vector_to_scan_pdf([(60, 120, f"Cedula {FAKE_ID}", 14)])
    in_pdf = tmp_path / "bad_coords.pdf"
    out_pdf = tmp_path / "bad_coords_out.pdf"
    in_pdf.write_bytes(pdf_bytes)

    ent = PIIEntity(category=EntityCategory.ECUADOR_CEDULA, original_text=FAKE_ID, page_or_section="1",
                    content_origin="ocr", bounding_boxes=bad_boxes)
    engine = PDFEngine(ocr_provider=PixelAwareStubOCR({}))
    passed, warnings = engine.anonymize(str(in_pdf), str(out_pdf), [ent], AnonymizationStrategy.REDACTION, {})
    assert passed is False
    assert not out_pdf.exists()
    assert FAKE_ID not in " ".join(warnings)


def test_verifier_detects_tampered_pixels_residual_ocr_and_ocr_failure(tmp_path, caplog):
    """Independent verifier MUST reject unmasked pixels, residual OCR text, and OCR timeout/unavailability."""
    caplog.set_level(logging.DEBUG)
    pdf_bytes, src_hashes, gt = _render_vector_to_scan_pdf([(60, 120, f"Cedula {FAKE_ID}", 14)])
    unredacted_pdf = tmp_path / "unredacted.pdf"
    unredacted_pdf.write_bytes(pdf_bytes)

    ent = PIIEntity(category=EntityCategory.ECUADOR_CEDULA, original_text=FAKE_ID, page_or_section="1",
                    content_origin="ocr", bounding_boxes=[gt[FAKE_ID]])
    box = BoundingBox(gt[FAKE_ID]["x0"], gt[FAKE_ID]["y0"], gt[FAKE_ID]["x1"], gt[FAKE_ID]["y1"], "pdf_points")
    fake_report = VisualRedactionReport(
        visually_redacted_pages=[1],
        masked_output_boxes={1: [box]},
        source_image_hashes=src_hashes,
    )

    # 1. Feeding unredacted PDF to verifier MUST fail on image hash, pixel opacity, AND OCR!
    verifier = VisualRedactionVerifier(ocr_provider=PixelAwareStubOCR({1: [(FAKE_ID, gt[FAKE_ID], 595.0, 842.0)]}))
    passed, warnings, details = verifier.verify(str(unredacted_pdf), [ent], fake_report)
    assert passed is False
    assert details["structural_passed"] is False
    assert details["pixel_mask_passed"] is False
    assert details["ocr_verification_passed"] is False
    assert FAKE_ID not in " ".join(warnings)

    # 2. OCR timeout/error during verification MUST fail closed!
    out_pdf = tmp_path / "clean_but_ocr_fails.pdf"
    engine_fail_verify = PDFEngine(ocr_provider=PixelAwareStubOCR({1: [(FAKE_ID, gt[FAKE_ID], 595.0, 842.0)]}, fail_verify=True))
    ok2, warns2 = engine_fail_verify.anonymize(str(unredacted_pdf), str(out_pdf), [ent], AnonymizationStrategy.REDACTION, {})
    assert ok2 is False
    assert not out_pdf.exists()
    assert FAKE_ID not in " ".join(warns2)
    assert FAKE_ID not in caplog.text

    # 3. OCR disabled during anonymize MUST fail closed!
    engine_disabled = PDFEngine(ocr_provider=PixelAwareStubOCR({}), ocr_config={"enabled": False})
    ok3, _ = engine_disabled.anonymize(str(unredacted_pdf), str(out_pdf), [ent], AnonymizationStrategy.REDACTION, {})
    assert ok3 is False
    assert not out_pdf.exists()


def test_error_during_rasterization_cleans_up_temp_files(tmp_path, monkeypatch):
    pdf_bytes, _, gt = _render_vector_to_scan_pdf([(60, 120, f"Cedula {FAKE_ID}", 14)])
    in_pdf = tmp_path / "crash.pdf"
    out_pdf = tmp_path / "crash_out.pdf"
    in_pdf.write_bytes(pdf_bytes)

    def _boom(*args, **kwargs):
        raise RuntimeError(f"simulated failure containing {FAKE_ID}")

    monkeypatch.setattr(VisualPDFRedactor, "redact_and_reconstruct", _boom)
    ent = PIIEntity(category=EntityCategory.ECUADOR_CEDULA, original_text=FAKE_ID, page_or_section="1",
                    content_origin="ocr", bounding_boxes=[gt[FAKE_ID]])
    passed, warnings = PDFEngine(ocr_provider=PixelAwareStubOCR({})).anonymize(
        str(in_pdf), str(out_pdf), [ent], AnonymizationStrategy.REDACTION, {}
    )
    assert passed is False
    assert not out_pdf.exists()
    assert not list(tmp_path.glob("*.tmp"))
    assert FAKE_ID not in " ".join(warnings)


def test_low_confidence_and_unreadable_pages_stay_review_required_and_blocked(client, tmp_path):
    """Low-confidence / unreadable pages MUST stay in REVIEW_REQUIRED and refuse anonymization."""
    rng = np.random.default_rng(123)
    noise = rng.integers(30, 220, size=(800, 600), dtype=np.uint8)
    doc = pymupdf.open()
    p = doc.new_page(width=595, height=842)
    p.insert_image(p.rect, stream=pymupdf.Pixmap(pymupdf.csGRAY, 600, 800, noise.tobytes(), False).tobytes("png"))
    data = doc.tobytes()
    doc.close()

    job_id, h = upload_ok(client, "ilegible.pdf", data)
    an = client.post(f"/api/v1/documents/{job_id}/analyze", headers=h).json()
    assert an["status"] == "REVIEW_REQUIRED"
    assert an["visual_redaction_blocked"] is True
    assert an["review_required"] is True

    anon = client.post(f"/api/v1/documents/{job_id}/anonymize", headers=h, json={})
    assert anon.status_code == 422
    assert anon.json()["code"] == "visual_redaction_unsupported"
    assert client.get(f"/api/v1/documents/{job_id}/download", headers=h).status_code == 404


# =====================================================================
# 6. Real Tesseract End-to-End Irreversible Visual Redaction Tests
# =====================================================================
@pytest.mark.skipif(not HAS_TESSERACT, reason="tesseract binary not installed in current host environment")
def test_real_tesseract_critical_e2e_scanned_irreversible_redaction(client, tmp_path):
    """
    CRITICAL END-TO-END TEST WITH REAL TESSERACT:
    Upload scanned PDF -> OCR -> HybridPIIDetector -> Irreversible pixel redaction ->
    Download -> Reopen -> Forensic check (no text layer, no source image hash, no metadata) ->
    Re-render -> Independent Tesseract OCR confirms ALL protected values are GONE!
    """
    pdf_bytes, src_hashes, _ = _render_vector_to_scan_pdf(
        lines=[
            (60, 90, "CONTRATO DE PRESTACION DE SERVICIOS", 15),
            (60, 140, f"Comparece {FAKE_NAME}", 15),
            (60, 190, f"Cedula de identidad: {FAKE_ID}", 15),
            (60, 240, f"Telefono de contacto: {FAKE_PHONE}", 15),
            (60, 290, f"Placa asignada: {FAKE_PLATE}", 15),
        ],
        add_attachment=True,
        add_metadata=True,
        add_annot=True,
    )
    job_id, h = upload_ok(client, "contrato_escaneado.pdf", pdf_bytes)
    an = client.post(f"/api/v1/documents/{job_id}/analyze", headers=h).json()
    assert an["status"] == "ANALYZED"
    assert an["requires_visual_redaction"] is True
    assert an["visual_redaction_blocked"] is False
    assert an["total_entities"] >= 4

    anon_res = client.post(f"/api/v1/documents/{job_id}/anonymize", headers=h, json={"strategy": "REDACTION"})
    assert anon_res.status_code == 200, anon_res.text
    anon_body = anon_res.json()
    assert anon_body["status"] == "COMPLETED"
    assert anon_body["visual_redaction_applied"] is True
    assert anon_body["visually_redacted_pages"] == [1]
    assert anon_body["verification_details"]["pixel_mask_passed"] is True
    assert anon_body["verification_details"]["ocr_verification_passed"] is True

    out_bytes = client.get(f"/api/v1/documents/{job_id}/download", headers=h).content
    out_path = tmp_path / "downloaded_anon.pdf"
    out_path.write_bytes(out_bytes)

    # Forensic inspection
    protected = [e["original_text"] for e in an["entities"] if e["selected"]]
    _forensic_inspect_output(out_path, src_hashes, protected, [1])

    # Independent re-render + fresh Tesseract OCR check
    rdoc = pymupdf.open(str(out_path))
    rpix = rdoc[0].get_pixmap(dpi=200, colorspace=pymupdf.csGRAY, alpha=False)
    ocr_after = TesseractOCRProvider(language="spa").recognize_image(
        rpix.tobytes("png"), 1, rpix.width, rpix.height, rdoc[0].rect.width, rdoc[0].rect.height, 200
    )
    rdoc.close()
    assert ocr_after.error is None
    # Non-PII header text must remain legible, while ALL protected PII must be completely gone!
    assert "CONTRATO" in ocr_after.text.upper()
    assert FAKE_ID not in ocr_after.text
    assert "987654321" not in ocr_after.text.replace(" ", "")
    assert "Carlos Mendoza" not in ocr_after.text
    assert FAKE_PLATE not in ocr_after.text

    # Job directory cleanup after delete
    job_dir = use_cases.storage.get_job_dir(job_id)
    assert client.delete(f"/api/v1/documents/{job_id}", headers=h).status_code == 204
    assert not job_dir.exists()


@pytest.mark.skipif(not HAS_TESSERACT, reason="tesseract binary not installed in current host environment")
@pytest.mark.parametrize("rotation", [90, 180, 270])
def test_real_tesseract_rotated_pages_90_180_270_irreversible_redaction(tmp_path, rotation):
    """Rotated 90, 180, and 270 degree scanned pages: OCR (+OSD) -> pixel mask -> verified gone."""
    src = pymupdf.open()
    w, h = (842, 595) if rotation in (90, 270) else (595, 842)
    sp = src.new_page(width=w, height=h)
    sp.insert_text((90, 140), "CERTIFICADO DE PRUEBA ROTADO", fontsize=16)
    sp.insert_text((90, 190), f"Comparece {FAKE_NAME}", fontsize=16)
    sp.insert_text((90, 240), f"Cedula: {FAKE_ID}", fontsize=16)
    png = sp.get_pixmap(dpi=200, colorspace=pymupdf.csGRAY, alpha=False).tobytes("png")
    src.close()

    doc = pymupdf.open()
    p = doc.new_page(width=595, height=842)
    p.set_rotation(rotation)
    p.insert_image(p.rect, stream=png, rotate=0)
    in_pdf = tmp_path / f"rot_{rotation}.pdf"
    out_pdf = tmp_path / f"rot_{rotation}_anon.pdf"
    doc.save(str(in_pdf))
    doc.close()

    engine = PDFEngine()
    extracted = engine.extract_document(str(in_pdf))
    ents = enrich_entities_with_ocr_metadata(
        HybridPIIDetector().detect_entities(extracted["blocks"]),
        extracted["blocks"],
    )
    assert any(e.original_text == FAKE_ID for e in ents), f"OCR missed cédula on rot {rotation}"

    passed, warnings = engine.anonymize(str(in_pdf), str(out_pdf), ents, AnonymizationStrategy.REDACTION, {})
    assert passed is True, f"rot {rotation} verification failed: {warnings}"
    assert out_pdf.exists()
    out_doc = pymupdf.open(str(out_pdf))
    assert out_doc[0].get_text("text").strip() == ""
    out_doc.close()


@pytest.mark.skipif(not HAS_TESSERACT, reason="tesseract binary not installed in current host environment")
def test_real_tesseract_tiled_and_background_scans_irreversibly_redacted(tmp_path):
    """Tiled horizontal strips & full raster background are reconstructed into a single clean masked raster."""
    from tests.test_ocr import _make_tiled_scan_pdf

    in_pdf = tmp_path / "tiled_real.pdf"
    out_pdf = tmp_path / "tiled_real_anon.pdf"
    in_pdf.write_bytes(_make_tiled_scan_pdf(horizontal=True, n_strips=40))

    engine = PDFEngine()
    extracted = engine.extract_document(str(in_pdf))
    ents = enrich_entities_with_ocr_metadata(
        HybridPIIDetector().detect_entities(extracted["blocks"]),
        extracted["blocks"],
    )
    assert any(e.original_text == FAKE_ID for e in ents)

    passed, warnings = engine.anonymize(str(in_pdf), str(out_pdf), ents, AnonymizationStrategy.REDACTION, {})
    assert passed is True, warnings

    # All 40 original strips must be gone — replaced by a SINGLE reconstructed raster!
    out_doc = pymupdf.open(str(out_pdf))
    assert len(out_doc[0].get_images(full=False)) == 1
    assert out_doc[0].get_text("text").strip() == ""
    out_doc.close()


# =====================================================================
# 7. Batched Visual Anonymization, Assembly & Cleanup (RC1)
# =====================================================================
def _make_multipage_scanned_pdf(num_pages: int = 5) -> Tuple[bytes, Set[str], Dict[int, Dict[str, Any]]]:
    """Builds a multi-page scanned PDF with one unique fake cédula line per page."""
    out = pymupdf.open()
    all_hashes: Set[str] = set()
    gt_by_page: Dict[int, Dict[str, Any]] = {}
    for pno in range(1, num_pages + 1):
        single_bytes, hashes, gt = _render_vector_to_scan_pdf(
            lines=[
                (60, 100, f"PAGINA {pno} EXPEDIENTE DE PRUEBA", 14),
                (60, 160, f"Cedula de identidad: {FAKE_ID}", 14),
            ],
            add_metadata=(pno == 1),
        )
        all_hashes.update(hashes)
        box = dict(gt[FAKE_ID])
        box["page"] = pno
        gt_by_page[pno] = box
        sdoc = pymupdf.open(stream=single_bytes, filetype="pdf")
        out.insert_pdf(sdoc)
        sdoc.close()
    data = out.tobytes(garbage=4, deflate=True)
    out.close()
    return data, all_hashes, gt_by_page


def test_batched_visual_redaction_and_assembly_cleans_up_batch_files(tmp_path, monkeypatch):
    """
    Multi-page visual anonymization via bounded batches + worker assembly:
    verifies all pages are reconstructed cleanly, batch_*.pdf files are deleted,
    and aggregated verification_details reflect every batch.
    """
    from anondoc.application.dtos import AnonymizeRequestDTO
    from anondoc.application.use_cases import DocumentUseCases
    from anondoc.config import AppConfig
    from anondoc.domain.entities import JobStatus
    from anondoc.infrastructure.anonymization.visual_redactor import assemble_verified_batches
    from anondoc.infrastructure.storage.temp_storage import SecureStorageService

    num_pages = 5
    pdf_bytes, src_hashes, gt_by_page = _make_multipage_scanned_pdf(num_pages)

    storage = SecureStorageService(base_dir=tmp_path / "jobs")
    uc = DocumentUseCases(storage=storage)

    monkeypatch.setattr(AppConfig, "VISUAL_REDACTION_BATCH_PAGES", 2)
    monkeypatch.setattr(AppConfig, "OCR_BATCH_PAGES", 2)

    stub_ocr = PixelAwareStubOCR({
        pno: [(FAKE_ID, gt_by_page[pno], 595.0, 842.0)]
        for pno in range(1, num_pages + 1)
    })

    worker_calls = []

    def _local_worker(req, cwd):
        worker_calls.append(req["op"])
        op = req["op"]
        if op == "inspect":
            from anondoc.infrastructure.security.inspector import inspect_document
            return {"ok": True, **inspect_document(req["path"], req["fmt"], int(req["size"]))}
        if op == "anonymize":
            from anondoc.worker import _deserialize_entities
            engine = PDFEngine(ocr_provider=stub_ocr, ocr_config=req.get("ocr"))
            passed, warnings = engine.anonymize(
                input_path=req["path"],
                output_path=req["output"],
                entities=_deserialize_entities(req["entities"]),
                strategy=AnonymizationStrategy(req["strategy"]),
                pseudonym_map={},
                custom_placeholder=req.get("placeholder"),
                page_start=req.get("page_start"),
                page_end=req.get("page_end"),
            )
            details = engine.last_anonymize_details
            return {
                "ok": True,
                "verification_passed": passed,
                "warnings": warnings,
                "visual_redaction_applied": details["visual_redaction_applied"],
                "visually_redacted_pages": details["visually_redacted_pages"],
                "verification_details": details["verification_details"],
            }
        if op == "assemble_pdf":
            from anondoc.worker import _deserialize_entities
            passed, warnings = assemble_verified_batches(
                batch_paths=req["batch_paths"],
                output_path=req["output"],
                expected_pages=int(req["expected_pages"]),
                selected_entities=[e for e in _deserialize_entities(req["entities"]) if e.selected],
                visual_pages=req["visual_pages"],
            )
            return {"ok": True, "verification_passed": passed, "warnings": warnings}
        raise AssertionError(f"unexpected op {op}")

    monkeypatch.setattr("anondoc.application.use_cases.run_worker", _local_worker)

    up = uc.upload_document("lotes.pdf", pdf_bytes)
    from anondoc.application.job_manager import job_manager
    job = job_manager.get_authorized_job(up.job_id, up.access_token)
    assert job is not None and job.page_count == 5

    # Populate analyzed state directly with validated OCR entity boxes across all 5 pages.
    job.status = JobStatus.ANALYZED
    job.requires_visual_redaction = True
    job.has_unredactable_scanned_pages = False
    job.entities = [
        PIIEntity(
            category=EntityCategory.ECUADOR_CEDULA,
            original_text=FAKE_ID,
            page_or_section="1",
            content_origin="ocr",
            bounding_boxes=[gt_by_page[pno] for pno in range(1, num_pages + 1)],
        )
    ]

    resp = uc.anonymize_document(job, AnonymizeRequestDTO(strategy=AnonymizationStrategy.REDACTION))
    assert resp.status == JobStatus.COMPLETED
    assert resp.visual_redaction_applied is True
    assert resp.visually_redacted_pages == [1, 2, 3, 4, 5]
    assert resp.verification_details["batches_processed"] == 3
    assert resp.verification_details["pages_verified"] == 5
    assert resp.verification_details["regions_pixel_verified"] == 5
    assert worker_calls == ["inspect", "anonymize", "anonymize", "anonymize", "assemble_pdf"]

    # Zero leftover batch_*.pdf files in job directory!
    job_dir = storage.get_job_dir(up.job_id)
    assert not list(job_dir.glob("batch_*.pdf"))
    assert Path(job.anonymized_path).exists()

    _forensic_inspect_output(Path(job.anonymized_path), src_hashes, [FAKE_ID], [1, 2, 3, 4, 5])
    uc.delete_job(job)


def test_batched_visual_redaction_fail_closed_cleans_up_on_mid_batch_error(tmp_path, monkeypatch):
    """If batch 2 fails verification or times out, all batch_*.pdf and output are purged and job becomes FAILED."""
    from anondoc.application.dtos import AnonymizeRequestDTO
    from anondoc.application.use_cases import DocumentUseCases, VerificationFailed
    from anondoc.config import AppConfig
    from anondoc.domain.entities import JobStatus
    from anondoc.infrastructure.sandbox.runner import WorkerError
    from anondoc.infrastructure.storage.temp_storage import SecureStorageService

    pdf_bytes, _, gt_by_page = _make_multipage_scanned_pdf(4)
    storage = SecureStorageService(base_dir=tmp_path / "jobs_fail")
    uc = DocumentUseCases(storage=storage)
    monkeypatch.setattr(AppConfig, "VISUAL_REDACTION_BATCH_PAGES", 2)

    call_no = {"anon": 0}

    def _failing_worker(req, cwd):
        if req["op"] == "inspect":
            from anondoc.infrastructure.security.inspector import inspect_document
            return {"ok": True, **inspect_document(req["path"], req["fmt"], int(req["size"]))}
        if req["op"] == "anonymize":
            call_no["anon"] += 1
            Path(req["output"]).write_bytes(b"%PDF-1.4 dummy batch")
            if call_no["anon"] == 1:
                return {
                    "ok": True,
                    "verification_passed": True,
                    "warnings": [],
                    "visual_redaction_applied": True,
                    "visually_redacted_pages": [1, 2],
                    "verification_details": {"pages_verified": 2, "regions_pixel_verified": 2},
                }
            return {
                "ok": True,
                "verification_passed": False,
                "warnings": ["Falla de verificación simulada en lote 2."],
                "visual_redaction_applied": True,
                "visually_redacted_pages": [3, 4],
                "verification_details": {"ocr_verification_passed": False, "pages_verified": 1},
            }
        raise AssertionError("assemble_pdf must never be called after a failed batch")

    monkeypatch.setattr("anondoc.application.use_cases.run_worker", _failing_worker)

    up = uc.upload_document("lotes_fail.pdf", pdf_bytes)
    from anondoc.application.job_manager import job_manager
    job = job_manager.get_authorized_job(up.job_id, up.access_token)
    job.status = JobStatus.ANALYZED
    job.requires_visual_redaction = True
    job.has_unredactable_scanned_pages = False
    job.entities = [
        PIIEntity(
            category=EntityCategory.ECUADOR_CEDULA,
            original_text=FAKE_ID,
            page_or_section="1",
            content_origin="ocr",
            bounding_boxes=[gt_by_page[p] for p in range(1, 5)],
        )
    ]

    with pytest.raises(VerificationFailed):
        uc.anonymize_document(job, AnonymizeRequestDTO(strategy=AnonymizationStrategy.REDACTION))

    job_dir = storage.get_job_dir(up.job_id)
    assert job.status == JobStatus.FAILED
    assert not list(job_dir.glob("batch_*.pdf"))
    assert not (job_dir / "anonymized.pdf").exists()

    # Now test global timeout fail-closed cleanup as well
    job.status = JobStatus.ANALYZED
    monkeypatch.setattr(AppConfig, "MAX_ANONYMIZE_TIMEOUT_SECONDS", -1)
    with pytest.raises(WorkerError) as exc_info:
        uc.anonymize_document(job, AnonymizeRequestDTO(strategy=AnonymizationStrategy.REDACTION))
    assert exc_info.value.code == "timeout"
    assert job.status == JobStatus.FAILED
    assert not list(job_dir.glob("batch_*.pdf"))
    uc.delete_job(job)


def test_worker_assemble_pdf_rejects_path_traversal(tmp_path, monkeypatch):
    """Worker assemble_pdf MUST reject any batch or output path outside cwd."""
    from anondoc.infrastructure.security.inspector import DocumentRejected
    from anondoc.worker import handle

    job_dir = tmp_path / "job_cwd"
    job_dir.mkdir()
    monkeypatch.chdir(job_dir)

    with pytest.raises(DocumentRejected) as exc_info:
        handle({
            "op": "assemble_pdf",
            "batch_paths": [str(tmp_path / "outside.pdf")],
            "output": str(job_dir / "anonymized.pdf"),
            "expected_pages": 1,
            "visual_pages": [1],
            "entities": [],
        })
    assert exc_info.value.code == "invalid_path"

    with pytest.raises(DocumentRejected) as exc_info2:
        handle({
            "op": "assemble_pdf",
            "batch_paths": [str(job_dir / "batch_0.pdf")],
            "output": str(tmp_path / "escape.pdf"),
            "expected_pages": 1,
            "visual_pages": [1],
            "entities": [],
        })
    assert exc_info2.value.code == "invalid_path"


def test_manual_entity_without_coords_fails_closed_on_scanned_pdf(tmp_path):
    """Manual entity with page_or_section='Manual' and no OCR coords MUST fail closed on scanned PDFs."""
    pdf_bytes, _, _ = _render_vector_to_scan_pdf([(60, 120, f"Cedula {FAKE_ID}", 14)])
    in_pdf = tmp_path / "manual_scan.pdf"
    out_pdf = tmp_path / "manual_scan_out.pdf"
    in_pdf.write_bytes(pdf_bytes)

    manual_ent = PIIEntity(
        category=EntityCategory.ECUADOR_CEDULA,
        original_text=FAKE_ID,
        page_or_section="Manual",
        selected=True,
        is_manual=True,
        content_origin="native_text",
        bounding_boxes=[],
    )
    engine = PDFEngine(ocr_provider=PixelAwareStubOCR({}))
    passed, warnings = engine.anonymize(str(in_pdf), str(out_pdf), [manual_ent], AnonymizationStrategy.REDACTION, {})
    assert passed is False
    assert not out_pdf.exists()
    assert FAKE_ID not in " ".join(warnings)


def test_gliner_span_mismatch_and_unavailable_never_leak_pii(caplog):
    """
    Validates GLiNER degradation when unavailable (`PARTIAL` / `unavailable`) AND confirms
    that span mismatches / inference errors never write document PII to logs.
    """
    from anondoc.infrastructure.detection.composite_detector import CompositePIIDetector
    from anondoc.infrastructure.detection.gliner_detector import GLiNERDetector

    caplog.set_level(logging.DEBUG)

    # 1. Unavailable GLiNER (not installed or model missing) -> graceful partial fallback
    class _UnavailableGLiNER:
        is_ready = False

        def detect_entities(self, blocks):
            raise AssertionError("must not call detect_entities when unavailable")

    comp = CompositePIIDetector(semantic_detector=_UnavailableGLiNER())
    blocks = [{"text": f"Comparece {FAKE_NAME} con cédula {FAKE_ID}.", "page_or_section": "1"}]
    ents = comp.detect_entities(blocks)
    assert comp.last_analysis_was_partial is True
    assert comp.last_partial_reason == "unavailable"
    assert any(e.original_text == FAKE_ID for e in ents)

    # 2. Mismatched span in GLiNERDetector must NOT log raw document text / PII
    det = GLiNERDetector.__new__(GLiNERDetector)
    det.model_name = "stub"
    det.threshold = 0.5
    det.labels_map = {"persona": EntityCategory.PERSON}
    det.labels = ["persona"]
    det.device = "cpu"
    det.inference_timeout_seconds = 5.0
    import concurrent.futures
    import threading
    det._admission_slot = threading.Semaphore(1)
    det._executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)

    class _MismatchModel:
        def predict_entities(self, text, labels, threshold=0.5, flat_ner=True):
            return [{"label": "persona", "start": 0, "end": 5, "text": FAKE_ID, "score": 0.9}]

    det._model = _MismatchModel()
    try:
        res = det.detect_entities(blocks)
        assert res == []
    finally:
        det.close()

    assert FAKE_ID not in caplog.text
    assert FAKE_NAME not in caplog.text
