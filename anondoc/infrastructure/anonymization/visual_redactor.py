"""
Phase 2: Irreversible pixel-level visual redaction, clean-room PDF reconstruction,
and independent post-redaction verification for scanned and mixed PDFs.

Security invariants:
- Redacts directly on raster pixel buffers in memory (no PDF annotations or overlays).
- Reconstructs visual pages into a brand-new PDF from the masked raster only,
  eliminating source scan images, hidden OCR layers, annotations, forms, attachments
  and metadata.
- Refuses to proceed (fail-closed) when mixed documents contain unanalyzed embedded
  images on digital pages, when pages are unreadable, or when selected entities lack
  valid pdf_points coordinates.
- Verifies the saved output independently by reopening, inspecting structure/hashes,
  re-rendering to confirm opaque mask pixels, and running independent local OCR.
- Never logs or includes PII in errors, warnings, or verification details.
"""
import gc
import hashlib
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
import pymupdf

from anondoc.domain.entities import (
    AnonymizationStrategy,
    BoundingBox,
    ContentOrigin,
    PIIEntity,
    PageClassification,
)
from anondoc.domain.interfaces import IOCRProvider
from anondoc.infrastructure.anonymization.anonymizer import AnonymizationStrategyEngine
from anondoc.infrastructure.ocr.coordinates import (
    compute_safe_render_dpi,
    image_bbox_to_pdf_bbox,
    pdf_bbox_to_image_bbox,
    unrotate_image_bbox,
    validate_pdf_bbox,
)
from anondoc.infrastructure.ocr.page_analyzer import PageAnalyzer, PageMetrics

ops_log = logging.getLogger("anondoc.ops")

VISUAL_CLASSIFICATIONS = {
    PageClassification.SCANNED,
    PageClassification.MIXED,
    PageClassification.EXISTING_OCR,
    PageClassification.UNREADABLE,
}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text or "")


def _digit_runs(text: str) -> str:
    """
    Collapses numeric separators (spaces, hyphens, dots, slashes, parens) inside contiguous
    numeric runs while preserving boundaries across alphabetic words so unrelated dates/folio
    numbers separated by text are never falsely concatenated into phantom phone/ID matches.
    """
    runs = [re.sub(r"\D", "", m) for m in re.findall(r"\d[\d\s.\-/()+]*", text or "")]
    return "|".join(r for r in runs if r)


class VisualRedactionError(Exception):
    """Fail-closed error raised when visual redaction cannot be completed safely."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class VisualRedactionReport:
    """Sanitized metadata handed from redaction to the independent verifier (zero PII)."""
    visually_redacted_pages: List[int] = field(default_factory=list)
    digital_redacted_pages: List[int] = field(default_factory=list)
    empty_pages: List[int] = field(default_factory=list)
    # Output-page coordinates (shifted by -page.rect.x0/-y0 into [0..w]x[0..h]) for independent pixel verification.
    masked_output_boxes: Dict[int, List[BoundingBox]] = field(default_factory=dict)
    # SHA-256 digests of original image streams on visually reconstructed pages (must NOT appear in output).
    source_image_hashes: Set[str] = field(default_factory=set)
    # Total pixel regions overwritten across all visual pages.
    total_masked_regions: int = 0
    # 0-based page offset of this output PDF relative to the source document (0 for full document).
    page_start: int = 0
    # Original source page CropBox origin (x0, y0) per 1-based page number (maps output coords back to source pdf_points).
    page_rect_origins: Dict[int, Tuple[float, float]] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)


class VisualPDFRedactor:
    """
    Reconstructs scanned and mixed PDFs into a brand-new clean document with
    irreversible pixel-level opaque masks over every validated entity region.
    """

    def __init__(
        self,
        render_dpi: int = 200,
        margin_pts: float = 3.0,
        max_pixels_per_page: int = 16_000_000,
        mask_rgb: Tuple[int, int, int] = (0, 0, 0),
    ):
        self.render_dpi = max(72, int(render_dpi))
        self.margin_pts = max(0.0, float(margin_pts))
        self.max_pixels_per_page = max(1_000_000, int(max_pixels_per_page))
        self.mask_rgb = tuple(int(max(0, min(255, c))) for c in mask_rgb)

    @staticmethod
    def _entity_target_page(entity: PIIEntity) -> Optional[int]:
        raw = str(entity.page_or_section or "").strip()
        if raw.isdigit():
            return int(raw)
        return None

    @staticmethod
    def _search_native_rects(page, entity: PIIEntity) -> List[BoundingBox]:
        """Finds native PDF text occurrences on a page as pdf_points BoundingBoxes."""
        orig = entity.original_text.strip()
        if not orig:
            return []
        page_text_norm = _norm(page.get_text("text"))
        norm_orig = re.sub(r"\s+", " ", orig).strip()
        dehyph = re.sub(r"-\s+", "", orig).strip()
        if not norm_orig or (norm_orig.lower() not in page_text_norm and dehyph.lower() not in page_text_norm):
            return []

        candidates = list(dict.fromkeys([
            orig, orig.upper(), orig.lower(), orig.title(),
            norm_orig, norm_orig.upper(), norm_orig.lower(), norm_orig.title(),
            dehyph, dehyph.upper(), dehyph.lower(), dehyph.title(),
        ]))
        boxes: List[BoundingBox] = []
        seen = set()
        for cand in candidates:
            if not cand:
                continue
            for r in page.search_for(cand):
                key = (round(r.x0, 2), round(r.y0, 2), round(r.x1, 2), round(r.y1, 2))
                if key not in seen:
                    seen.add(key)
                    boxes.append(BoundingBox(x0=r.x0, y0=r.y0, x1=r.x1, y1=r.y1, coord_space="pdf_points"))
        return boxes

    @staticmethod
    def _hash_page_images(doc, page) -> Set[str]:
        """Returns SHA-256 digests of all raw image streams referenced by `page`."""
        hashes: Set[str] = set()
        seen_xrefs: Set[int] = set()
        for img in page.get_images(full=False) or []:
            xref = int(img[0]) if len(img) > 0 else 0
            if xref <= 0 or xref in seen_xrefs:
                continue
            seen_xrefs.add(xref)
            try:
                extracted = doc.extract_image(xref)
                raw = extracted.get("image") if extracted else None
                if raw:
                    hashes.add(hashlib.sha256(raw).hexdigest())
                del extracted
            except Exception:  # noqa: BLE001
                ops_log.debug("op=hash_image_skip xref=%d", xref)
        return hashes

    @staticmethod
    def _is_grayscale_rgb(arr: np.ndarray) -> bool:
        """Fast sampled check to encode monochrome scans compactly as lossless grayscale PNG."""
        sub = arr[::4, ::4, :]
        return bool(np.array_equal(sub[:, :, 0], sub[:, :, 1]) and np.array_equal(sub[:, :, 0], sub[:, :, 2]))

    def redact_and_reconstruct(
        self,
        input_path: str,
        output_path: str,
        selected_entities: List[PIIEntity],
        strategy: AnonymizationStrategy,
        pseudonym_map: Dict[str, str],
        custom_placeholder: Optional[str] = None,
        page_start: Optional[int] = None,
        page_end: Optional[int] = None,
        precomputed_page_meta: Optional[List[Tuple[PageClassification, PageMetrics]]] = None,
        extra_boxes_by_page: Optional[Dict[int, List[BoundingBox]]] = None,
    ) -> VisualRedactionReport:
        """
        Performs fail-closed validation, pixel-level redaction of scanned/mixed/existing-OCR pages,
        vector redaction of clean digital pages (with zero unanalyzed embedded images), and writes
        a brand-new reconstructed PDF atomically to `output_path`.

        Optional [page_start, page_end) 0-based slice supports bounded batched worker execution
        while preserving whole-document security invariants (unreadable pages, mixed unanalyzed
        embedded images, coordinate validation).
        """
        out_file = Path(output_path).resolve()
        out_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = out_file.with_name(f".{out_file.name}.tmp")

        report = VisualRedactionReport()
        src_doc = pymupdf.open(input_path)
        out_doc = pymupdf.open()

        try:
            page_count = len(src_doc)
            start_idx = max(0, int(page_start)) if page_start is not None else 0
            end_idx = min(page_count, int(page_end)) if page_end is not None else page_count
            if start_idx >= end_idx and page_count > 0:
                raise VisualRedactionError(
                    "invalid_page_range",
                    "El rango de páginas solicitado para anonimización visual es inválido.",
                )
            report.page_start = start_idx
            slice_pages: Set[int] = set(range(start_idx + 1, end_idx + 1))

            page_meta: List[Tuple[PageClassification, PageMetrics]] = []
            page_rects: List[pymupdf.Rect] = [src_doc[i].rect for i in range(page_count)]
            visual_pages: Set[int] = set()
            digital_pages: List[int] = []
            digital_with_images: List[int] = []
            unreadable_pages: List[int] = []

            if precomputed_page_meta is not None and len(precomputed_page_meta) == page_count:
                page_meta = list(precomputed_page_meta)
            else:
                for idx in range(page_count):
                    pno = idx + 1
                    cls, metrics, _ = PageAnalyzer.analyze_page(src_doc[idx], pno)
                    page_meta.append((cls, metrics))

            for idx, (cls, metrics) in enumerate(page_meta):
                pno = idx + 1
                if cls in VISUAL_CLASSIFICATIONS:
                    visual_pages.add(pno)
                    if cls == PageClassification.UNREADABLE:
                        unreadable_pages.append(pno)
                elif cls == PageClassification.DIGITAL:
                    digital_pages.append(pno)
                    if metrics.image_count > 0:
                        digital_with_images.append(pno)

            if unreadable_pages:
                raise VisualRedactionError(
                    "unreadable_pages",
                    "Existen páginas ilegibles que impiden garantizar una anonimización visual segura.",
                )

            # Section 3.B: In mixed documents, unanalyzed embedded images on digital pages cannot remain exposed.
            if visual_pages and digital_with_images:
                raise VisualRedactionError(
                    "mixed_unanalyzed_images",
                    "El documento mixto contiene páginas digitales con imágenes incrustadas no analizadas; "
                    "por seguridad se bloquea la anonimización para evitar exposición residual.",
                )

            # Map and strictly validate every pdf_points bounding box targeting visual pages.
            boxes_by_page: Dict[int, List[BoundingBox]] = {pno: [] for pno in visual_pages}
            for ent in selected_entities:
                ent_page = self._entity_target_page(ent)
                targets_visual = (
                    getattr(ent, "content_origin", ContentOrigin.NATIVE_TEXT.value) == ContentOrigin.OCR.value
                    or (ent_page is not None and ent_page in visual_pages)
                    or any(
                        isinstance(b, dict) and b.get("page") in visual_pages
                        for b in (ent.bounding_boxes or [])
                    )
                )
                # Manual / page-unspecified entity on a document with visual pages:
                # fail-closed unless it actually matches native text on a digital page.
                if not targets_visual and visual_pages and ent_page is None and not (ent.bounding_boxes or []):
                    found_on_digital = any(
                        bool(self._search_native_rects(src_doc[dp - 1], ent))
                        for dp in digital_pages
                    )
                    if not found_on_digital:
                        targets_visual = True

                valid_for_entity = 0
                for raw_box in (ent.bounding_boxes or []):
                    if not isinstance(raw_box, dict):
                        raise VisualRedactionError(
                            "invalid_coordinates",
                            "Se detectaron coordenadas OCR malformadas; operación cancelada por seguridad.",
                        )
                    b_page = raw_box.get("page", ent_page)
                    if not isinstance(b_page, int) or b_page < 1 or b_page > page_count:
                        raise VisualRedactionError(
                            "invalid_coordinates",
                            "Una entidad contiene una referencia de página fuera de rango; operación cancelada.",
                        )
                    rect = page_rects[b_page - 1]
                    validated = validate_pdf_bbox(
                        raw_box,
                        page_rect_x0=float(rect.x0),
                        page_rect_y0=float(rect.y0),
                        page_rect_width=float(rect.width),
                        page_rect_height=float(rect.height),
                    )
                    if validated is None:
                        raise VisualRedactionError(
                            "invalid_coordinates",
                            "Coordenadas OCR inválidas o fuera de los límites de página; operación cancelada por seguridad.",
                        )
                    if b_page in boxes_by_page:
                        if b_page in slice_pages:
                            boxes_by_page[b_page].append(validated)
                        valid_for_entity += 1

                # For MIXED / EXISTING_OCR pages in this slice (and entity's target page for validation),
                # also add any native/invisible text layer rects matching this entity.
                for pno in visual_pages:
                    if pno not in slice_pages and pno != ent_page:
                        continue
                    cls, _ = page_meta[pno - 1]
                    if cls in (PageClassification.MIXED, PageClassification.EXISTING_OCR):
                        native_hits = self._search_native_rects(src_doc[pno - 1], ent)
                        if native_hits:
                            if pno in slice_pages:
                                boxes_by_page[pno].extend(native_hits)
                            if ent_page == pno or ent_page is None:
                                valid_for_entity += len(native_hits)

                if targets_visual and valid_for_entity == 0:
                    raise VisualRedactionError(
                        "missing_coordinates",
                        "Una o más entidades seleccionadas en páginas escaneadas carecen de coordenadas fiables; "
                        "se requiere revisión antes de anonimizar.",
                    )

            # Merge any validated residual boxes discovered by an independent verification pass.
            if extra_boxes_by_page:
                for b_page, extra_list in extra_boxes_by_page.items():
                    if b_page in boxes_by_page and b_page in slice_pages:
                        rect = page_rects[b_page - 1]
                        for eb in extra_list:
                            validated = validate_pdf_bbox(
                                eb.to_dict() if hasattr(eb, "to_dict") else eb,
                                page_rect_x0=float(rect.x0),
                                page_rect_y0=float(rect.y0),
                                page_rect_width=float(rect.width),
                                page_rect_height=float(rect.height),
                            )
                            if validated is not None:
                                boxes_by_page[b_page].append(validated)

            category_counters: Dict[str, int] = {}

            # Reconstruct requested page slice strictly page by page into brand-new `out_doc`.
            for idx in range(start_idx, end_idx):
                pno = idx + 1
                page = src_doc[idx]
                cls, _ = page_meta[idx]
                rect = page.rect

                if cls == PageClassification.EMPTY:
                    out_doc.new_page(width=float(rect.width), height=float(rect.height))
                    report.empty_pages.append(pno)
                    continue

                if cls == PageClassification.DIGITAL:
                    # Safe pure-vector digital page (0 embedded images): apply native stream redaction,
                    # delete annotations, and copy only this clean page into out_doc.
                    for ent in selected_entities:
                        hits = self._search_native_rects(page, ent)
                        if not hits:
                            continue
                        replacement = AnonymizationStrategyEngine.generate_replacement(
                            entity=ent,
                            strategy=strategy,
                            pseudonym_map=pseudonym_map,
                            category_counters=category_counters,
                            custom_placeholder=custom_placeholder,
                        )
                        for box in hits:
                            page.add_redact_annot(
                                pymupdf.Rect(box.x0, box.y0, box.x1, box.y1),
                                text=replacement,
                                fontname="helv",
                                fontsize=8,
                                align=pymupdf.TEXT_ALIGN_CENTER,
                                fill=(0.95, 0.95, 0.95),
                                text_color=(0.1, 0.1, 0.1),
                            )
                    page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE)
                    for annot in list(page.annots() or []):
                        page.delete_annot(annot)
                    out_doc.insert_pdf(src_doc, from_page=idx, to_page=idx)
                    report.digital_redacted_pages.append(pno)
                    continue

                # Visual page (SCANNED, MIXED, EXISTING_OCR): irreversible pixel-level redaction + clean raster rebuild
                report.source_image_hashes.update(self._hash_page_images(src_doc, page))

                safe_dpi = compute_safe_render_dpi(
                    page_width_pts=float(rect.width),
                    page_height_pts=float(rect.height),
                    target_dpi=self.render_dpi,
                    max_pixels=self.max_pixels_per_page,
                )
                mat = pymupdf.Matrix(safe_dpi / 72.0, safe_dpi / 72.0)
                pix = page.get_pixmap(matrix=mat, colorspace=pymupdf.csRGB, alpha=False)
                img_w, img_h = int(pix.width), int(pix.height)
                arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(img_h, img_w, 3).copy()
                del pix

                page_boxes = boxes_by_page.get(pno, [])
                out_boxes: List[BoundingBox] = []
                for box in page_boxes:
                    px0, py0, px1, py1 = pdf_bbox_to_image_bbox(
                        bbox=box,
                        image_width=img_w,
                        image_height=img_h,
                        page_rect_x0=float(rect.x0),
                        page_rect_y0=float(rect.y0),
                        page_rect_width=float(rect.width),
                        page_rect_height=float(rect.height),
                        margin_pts=self.margin_pts,
                    )
                    # Overwrite pixel data irreversibly in memory (solid opaque mask).
                    arr[py0:py1, px0:px1, 0] = self.mask_rgb[0]
                    arr[py0:py1, px0:px1, 1] = self.mask_rgb[1]
                    arr[py0:py1, px0:px1, 2] = self.mask_rgb[2]

                    # Store equivalent box in the reconstructed output page coordinates [0..width] x [0..height]
                    # (handles non-zero CropBox seamlessly).
                    out_boxes.append(
                        BoundingBox(
                            x0=max(0.0, box.x0 - float(rect.x0)),
                            y0=max(0.0, box.y0 - float(rect.y0)),
                            x1=min(float(rect.width), box.x1 - float(rect.x0)),
                            y1=min(float(rect.height), box.y1 - float(rect.y0)),
                            coord_space="pdf_points",
                        )
                    )

                # Lossless PNG encoding: grayscale when monochrome (smaller & sharper), RGB otherwise.
                if self._is_grayscale_rgb(arr):
                    gray = np.ascontiguousarray(arr[:, :, 0])
                    clean_pix = pymupdf.Pixmap(pymupdf.csGRAY, img_w, img_h, gray.tobytes(), False)
                    del gray
                else:
                    clean_pix = pymupdf.Pixmap(pymupdf.csRGB, img_w, img_h, arr.tobytes(), False)
                clean_png = clean_pix.tobytes("png")
                del clean_pix
                del arr

                # Brand-new upright page with identical visible dimensions & orientation, ZERO original objects/layers.
                new_page = out_doc.new_page(width=float(rect.width), height=float(rect.height))
                new_page.insert_image(new_page.rect, stream=clean_png)
                del clean_png
                gc.collect()

                report.visually_redacted_pages.append(pno)
                report.masked_output_boxes[pno] = out_boxes
                report.page_rect_origins[pno] = (float(rect.x0), float(rect.y0))
                report.total_masked_regions += len(out_boxes)

            # Final document-wide scrub on the brand-new reconstructed PDF.
            for out_page in out_doc:
                for annot in list(out_page.annots() or []):
                    out_page.delete_annot(annot)

            out_doc.scrub(
                attached_files=True,
                embedded_files=True,
                javascript=True,
                metadata=True,
                xml_metadata=True,
                thumbnails=True,
                hidden_text=True,
                remove_links=True,
                reset_fields=True,
                reset_responses=True,
                clean_pages=True,
            )
            out_doc.save(str(tmp_file), garbage=4, deflate=True, clean=True)
            os.replace(tmp_file, out_file)
            ops_log.info(
                "op=visual_redact result=ok visual_pages=%d digital_pages=%d regions=%d",
                len(report.visually_redacted_pages),
                len(report.digital_redacted_pages),
                report.total_masked_regions,
            )
            return report
        except Exception:
            if tmp_file.exists():
                try:
                    tmp_file.unlink()
                except OSError:
                    pass
            if out_file.exists():
                try:
                    out_file.unlink()
                except OSError:
                    pass
            raise
        finally:
            out_doc.close()
            src_doc.close()


class VisualRedactionVerifier:
    """
    Independent post-redaction verifier for visually anonymized PDFs.
    Reopens the saved output PDF from scratch and validates:
      1. Structural integrity (no attachments, annotations, form fields, metadata leaks).
      2. Reconstructed raster pages contain zero hidden text layers and zero original image streams.
      3. Re-rendered pixels inside every redacted region match the opaque mask color uniformly.
      4. Independent local OCR on re-rendered pages recovers none of the selected entities.
    """

    def __init__(
        self,
        ocr_provider: Optional[IOCRProvider] = None,
        verify_dpi: int = 200,
        max_pixels_per_page: int = 16_000_000,
        language: str = "spa",
        page_timeout_seconds: float = 20.0,
        mask_rgb: Tuple[int, int, int] = (0, 0, 0),
        max_pixel_delta: int = 12,
    ):
        self.ocr_provider = ocr_provider
        self.verify_dpi = max(72, int(verify_dpi))
        self.max_pixels_per_page = max(1_000_000, int(max_pixels_per_page))
        self.language = language
        self.page_timeout_seconds = float(page_timeout_seconds)
        self.mask_rgb = np.array(mask_rgb, dtype=np.int16)
        self.max_pixel_delta = int(max_pixel_delta)
        self.last_residual_boxes: Dict[int, List[BoundingBox]] = {}

    @staticmethod
    def _compile_matchers(
        selected_entities: List[PIIEntity],
    ) -> List[Tuple[PIIEntity, str, str, Optional[re.Pattern]]]:
        compiled: List[Tuple[PIIEntity, str, str, Optional[re.Pattern]]] = []
        for ent in selected_entities:
            orig_norm = _norm(ent.original_text)
            if not orig_norm:
                continue
            ent_digits = _digits(ent.original_text)
            pat = (
                re.compile(rf"(?<!\w){re.escape(orig_norm)}(?!\w)")
                if len(orig_norm) < 5 and orig_norm.isalpha()
                else None
            )
            compiled.append((ent, orig_norm, ent_digits, pat))
        return compiled

    @staticmethod
    def _matcher_present_in_text(
        orig_norm: str,
        ent_digits: str,
        pat: Optional[re.Pattern],
        norm_text: str,
        digits_text: str,
    ) -> bool:
        if pat is not None:
            if pat.search(norm_text):
                return True
        elif orig_norm in norm_text:
            return True
        if len(ent_digits) >= 7 and ent_digits in digits_text:
            return True
        return False

    @staticmethod
    def _entity_present_in_text(entity: PIIEntity, norm_text: str, digits_text: str) -> bool:
        orig_norm = _norm(entity.original_text)
        if not orig_norm:
            return False
        if len(orig_norm) < 5 and orig_norm.isalpha():
            if re.search(rf"(?<!\w){re.escape(orig_norm)}(?!\w)", norm_text):
                return True
        elif orig_norm in norm_text:
            return True

        # Check hyphen-joined / space-collapsed form for IDs, phones, cards, accounts
        ent_digits = _digits(entity.original_text)
        if len(ent_digits) >= 7 and ent_digits in digits_text:
            return True
        return False

    def verify(
        self,
        output_path: str,
        selected_entities: List[PIIEntity],
        report: VisualRedactionReport,
    ) -> Tuple[bool, List[str], Dict[str, Any]]:
        """
        Runs all independent verification checks. Fail-closed on any discrepancy or OCR unavailability.
        Returns (passed, warnings, verification_details) with zero PII.
        """
        self.last_residual_boxes = {}
        warnings: List[str] = []
        details: Dict[str, Any] = {
            "structural_passed": True,
            "pixel_mask_passed": True,
            "ocr_verification_passed": True,
            "pages_verified": 0,
            "regions_pixel_verified": 0,
        }
        passed = True
        visual_set = set(report.visually_redacted_pages)

        if visual_set and (self.ocr_provider is None or not self.ocr_provider.is_available()):
            details["ocr_verification_passed"] = False
            return (
                False,
                ["Falla de verificación: el motor OCR local no está disponible para confirmar la anonimización visual."],
                details,
            )

        compiled_matchers = self._compile_matchers(selected_entities)
        vdoc = pymupdf.open(output_path)
        try:
            # 1. Document-level structural checks
            if vdoc.embfile_count() > 0:
                passed = False
                details["structural_passed"] = False
                warnings.append("Falla de verificación: el PDF reconstruido aún contiene archivos adjuntos.")

            meta_norm = _norm(" ".join(str(v) for v in (vdoc.metadata or {}).values() if v))
            meta_digits = _digit_runs(meta_norm)
            for _ent, orig_norm, ent_digits, pat in compiled_matchers:
                if self._matcher_present_in_text(orig_norm, ent_digits, pat, meta_norm, meta_digits):
                    passed = False
                    details["structural_passed"] = False
                    warnings.append("Falla de verificación: un dato seleccionado persiste en los metadatos.")
                    break

            for idx, vpage in enumerate(vdoc):
                pno = report.page_start + idx + 1
                if list(vpage.annots() or []) or list(vpage.widgets() or []):
                    passed = False
                    details["structural_passed"] = False
                    warnings.append(f"Falla de verificación en página {pno}: persisten anotaciones o campos de formulario.")

                raw_text = (vpage.get_text("text") or "").strip()
                norm_text = _norm(raw_text)
                digits_text = _digit_runs(raw_text)

                if pno not in visual_set:
                    # Digital / empty page text verification
                    for ent, orig_norm, ent_digits, pat in compiled_matchers:
                        if self._matcher_present_in_text(orig_norm, ent_digits, pat, norm_text, digits_text):
                            passed = False
                            details["structural_passed"] = False
                            warnings.append(
                                f"Falla de verificación en página digital {pno}: un valor de categoría "
                                f"{ent.category.value} aún es extraíble."
                            )
                    continue

                # 2. Visually reconstructed page: MUST have ZERO hidden/residual text layer
                if raw_text:
                    passed = False
                    details["structural_passed"] = False
                    warnings.append(
                        f"Falla de verificación en página {pno}: persiste una capa de texto residual sobre el raster."
                    )

                # Must contain strictly the single reconstructed raster image, NEVER an original image stream
                page_imgs = vpage.get_images(full=False) or []
                if len(page_imgs) != 1:
                    passed = False
                    details["structural_passed"] = False
                    warnings.append(
                        f"Falla de verificación en página {pno}: estructura de imágenes inesperada ({len(page_imgs)})."
                    )
                else:
                    xref = int(page_imgs[0][0])
                    try:
                        img_data = vdoc.extract_image(xref).get("image") or b""
                        digest = hashlib.sha256(img_data).hexdigest()
                        del img_data
                        if digest in report.source_image_hashes:
                            passed = False
                            details["structural_passed"] = False
                            warnings.append(
                                f"Falla de verificación en página {pno}: se detectó conservación de la imagen original."
                            )
                    except Exception:  # noqa: BLE001
                        passed = False
                        details["structural_passed"] = False
                        warnings.append(f"Falla de verificación en página {pno}: no se pudo inspeccionar la imagen reconstruida.")

                # 3. Independent re-render & pixel-mask integrity verification
                rect = vpage.rect
                safe_dpi = compute_safe_render_dpi(
                    page_width_pts=float(rect.width),
                    page_height_pts=float(rect.height),
                    target_dpi=self.verify_dpi,
                    max_pixels=self.max_pixels_per_page,
                )
                mat = pymupdf.Matrix(safe_dpi / 72.0, safe_dpi / 72.0)
                vpix = vpage.get_pixmap(matrix=mat, colorspace=pymupdf.csRGB, alpha=False)
                img_w, img_h = int(vpix.width), int(vpix.height)
                varr = np.frombuffer(vpix.samples, dtype=np.uint8).reshape(img_h, img_w, 3)

                for box in report.masked_output_boxes.get(pno, []):
                    px0, py0, px1, py1 = pdf_bbox_to_image_bbox(
                        bbox=box,
                        image_width=img_w,
                        image_height=img_h,
                        page_rect_x0=float(rect.x0),
                        page_rect_y0=float(rect.y0),
                        page_rect_width=float(rect.width),
                        page_rect_height=float(rect.height),
                        margin_pts=0.0,
                    )
                    # Inset by 1 px on each side when large enough to avoid border interpolation artifacts.
                    ix0 = px0 + 1 if (px1 - px0) >= 4 else px0
                    ix1 = px1 - 1 if (px1 - px0) >= 4 else px1
                    iy0 = py0 + 1 if (py1 - py0) >= 4 else py0
                    iy1 = py1 - 1 if (py1 - py0) >= 4 else py1
                    patch = varr[iy0:iy1, ix0:ix1, :].astype(np.int16)
                    if patch.size == 0:
                        passed = False
                        details["pixel_mask_passed"] = False
                        warnings.append(f"Falla de verificación en página {pno}: región redactada vacía.")
                        continue
                    max_delta = int(np.max(np.abs(patch - self.mask_rgb)))
                    if max_delta > self.max_pixel_delta:
                        passed = False
                        details["pixel_mask_passed"] = False
                        warnings.append(
                            f"Falla de verificación en página {pno}: los píxeles de una región redactada no son opacos."
                        )
                    else:
                        details["regions_pixel_verified"] += 1

                # 4. Independent post-redaction OCR verification on the re-rendered output page
                gray_pix = vpage.get_pixmap(matrix=mat, colorspace=pymupdf.csGRAY, alpha=False)
                verify_png = gray_pix.tobytes("png")
                gray_samples = bytes(gray_pix.samples)
                del gray_pix
                del varr
                del vpix
                gc.collect()

                def _vpage_transform(
                    x0_px: float,
                    y0_px: float,
                    x1_px: float,
                    y1_px: float,
                    _iw: int = img_w,
                    _ih: int = img_h,
                    _pw: float = float(rect.width),
                    _ph: float = float(rect.height),
                ) -> BoundingBox:
                    return image_bbox_to_pdf_bbox(
                        x0_px=x0_px,
                        y0_px=y0_px,
                        x1_px=x1_px,
                        y1_px=y1_px,
                        image_width=_iw,
                        image_height=_ih,
                        page_rect_x0=0.0,
                        page_rect_y0=0.0,
                        page_rect_width=_pw,
                        page_rect_height=_ph,
                    )

                extra_results = []
                try:
                    ocr_res = self.ocr_provider.recognize_image(
                        image_bytes=verify_png,
                        page_number=pno,
                        image_width=img_w,
                        image_height=img_h,
                        page_width_pts=float(rect.width),
                        page_height_pts=float(rect.height),
                        render_dpi=safe_dpi,
                        language=self.language,
                        timeout_seconds=self.page_timeout_seconds,
                        coord_transformer=_vpage_transform,
                    )
                    extra_texts: List[str] = []
                    if (
                        ocr_res is not None
                        and ocr_res.error is None
                        and hasattr(self.ocr_provider, "detect_orientation")
                        and (ocr_res.average_confidence is None or ocr_res.average_confidence < 0.65)
                    ):
                        rot_cw, orient_conf = self.ocr_provider.detect_orientation(
                            verify_png, timeout_seconds=min(5.0, self.page_timeout_seconds)
                        )
                        if rot_cw in (90, 180, 270) and orient_conf >= 1.5:
                            arr_g = np.frombuffer(gray_samples, dtype=np.uint8).reshape(img_h, img_w)
                            rot_arr = np.ascontiguousarray(np.rot90(arr_g, k=-(rot_cw // 90)))
                            rh, rw = int(rot_arr.shape[0]), int(rot_arr.shape[1])
                            rpix = pymupdf.Pixmap(pymupdf.csGRAY, rw, rh, rot_arr.tobytes(), False)
                            rpng = rpix.tobytes("png")
                            del rpix, rot_arr, arr_g

                            def _unrot_vtransform(
                                x0_r: float,
                                y0_r: float,
                                x1_r: float,
                                y1_r: float,
                                _rot: int = rot_cw,
                                _ow: int = img_w,
                                _oh: int = img_h,
                            ) -> BoundingBox:
                                ox0, oy0, ox1, oy1 = unrotate_image_bbox(
                                    x0_r, y0_r, x1_r, y1_r,
                                    rotated_angle_cw=_rot,
                                    orig_width=_ow,
                                    orig_height=_oh,
                                )
                                return _vpage_transform(ox0, oy0, ox1, oy1)

                            rot_res = self.ocr_provider.recognize_image(
                                image_bytes=rpng,
                                page_number=pno,
                                image_width=rw,
                                image_height=rh,
                                page_width_pts=float(rect.width),
                                page_height_pts=float(rect.height),
                                render_dpi=safe_dpi,
                                language=self.language,
                                timeout_seconds=self.page_timeout_seconds,
                                coord_transformer=_unrot_vtransform,
                            )
                            del rpng
                            if rot_res and rot_res.error is None and rot_res.text:
                                extra_texts.append(rot_res.text)
                                extra_results.append(rot_res)
                except Exception:  # noqa: BLE001
                    ocr_res = None
                    extra_texts = []
                    extra_results = []
                finally:
                    del verify_png
                    del gray_samples
                    gc.collect()

                if ocr_res is None or ocr_res.error is not None:
                    passed = False
                    details["ocr_verification_passed"] = False
                    warnings.append(
                        f"Falla de verificación OCR posterior en página {pno}: el motor OCR no completó la comprobación."
                    )
                    continue

                combined_ocr_text = " ".join([ocr_res.text or ""] + extra_texts)
                ocr_norm = _norm(combined_ocr_text)
                ocr_digits = _digit_runs(combined_ocr_text)
                origin_x0, origin_y0 = report.page_rect_origins.get(pno, (0.0, 0.0))
                page_ocr_failed = False
                for ent, orig_norm, ent_digits, pat in compiled_matchers:
                    if self._matcher_present_in_text(orig_norm, ent_digits, pat, ocr_norm, ocr_digits):
                        if not page_ocr_failed:
                            passed = False
                            details["ocr_verification_passed"] = False
                            warnings.append(
                                f"Falla de verificación OCR en página {pno}: un dato de categoría "
                                f"{ent.category.value} sigue siendo legible tras la redacción visual."
                            )
                            page_ocr_failed = True
                        # Collect residual pdf_points boxes for bounded refinement (never logged or returned to API).
                        found_boxes = self._locate_residual_boxes(
                            ocr_results=[ocr_res] + extra_results,
                            orig_text=ent.original_text,
                            orig_norm=orig_norm,
                            ent_digits=ent_digits,
                            origin_x0=origin_x0,
                            origin_y0=origin_y0,
                        )
                        if found_boxes:
                            bucket = self.last_residual_boxes.setdefault(pno, [])
                            seen_keys = {
                                (round(b.x0, 1), round(b.y0, 1), round(b.x1, 1), round(b.y1, 1))
                                for b in bucket
                            }
                            for fb in found_boxes:
                                fk = (round(fb.x0, 1), round(fb.y0, 1), round(fb.x1, 1), round(fb.y1, 1))
                                if fk not in seen_keys:
                                    seen_keys.add(fk)
                                    bucket.append(fb)

                details["pages_verified"] += 1
        finally:
            vdoc.close()

        ops_log.info(
            "op=visual_verify passed=%s pages=%d regions=%d",
            passed,
            details["pages_verified"],
            details["regions_pixel_verified"],
        )
        return passed, warnings, details

    @staticmethod
    def _locate_residual_boxes(
        ocr_results: List[Any],
        orig_text: str,
        orig_norm: str,
        ent_digits: str,
        origin_x0: float,
        origin_y0: float,
    ) -> List[BoundingBox]:
        """Locates pdf_points boxes for residual OCR matches so a single closed-loop pass can mask them."""
        clean = re.sub(r"\s+", " ", orig_text or "").strip()
        if not clean:
            return []
        token_expr = r"\s+".join(re.escape(tok) for tok in clean.split())
        if len(orig_norm) < 5 and orig_norm.isalpha():
            pats = [re.compile(rf"(?<!\w){token_expr}(?!\w)", re.IGNORECASE)]
        else:
            pats = [re.compile(token_expr, re.IGNORECASE)]
        if len(ent_digits) >= 7:
            pats.append(re.compile(r"[\s.\-/()+]*".join(ent_digits)))

        boxes: List[BoundingBox] = []
        for res in ocr_results:
            txt = res.text or ""
            regs = getattr(res, "regions", None) or []
            if not txt or not regs:
                continue
            for p in pats:
                for m in p.finditer(txt):
                    matched = [
                        r for r in regs
                        if r.char_start < m.end() and r.char_end > m.start() and r.pdf_bbox is not None
                    ]
                    if not matched:
                        continue
                    by_line: Dict[Optional[int], List[BoundingBox]] = {}
                    for r in matched:
                        by_line.setdefault(r.line_index, []).append(r.pdf_bbox)
                    for lboxes in by_line.values():
                        boxes.append(
                            BoundingBox(
                                x0=min(b.x0 for b in lboxes) + origin_x0,
                                y0=min(b.y0 for b in lboxes) + origin_y0,
                                x1=max(b.x1 for b in lboxes) + origin_x0,
                                y1=max(b.y1 for b in lboxes) + origin_y0,
                                coord_space="pdf_points",
                            )
                        )
        return boxes


def assemble_verified_batches(
    batch_paths: List[str],
    output_path: str,
    expected_pages: int,
    selected_entities: List[PIIEntity],
    visual_pages: List[int],
) -> Tuple[bool, List[str]]:
    """
    Merges independently verified batch PDFs into a brand-new clean PDF atomically
    (opening one batch at a time to stay within RLIMIT_NOFILE and memory bounds),
    scrubs the assembled output, and performs a final independent structural check.
    Fail-closed: removes output on any discrepancy.
    """
    out_file = Path(output_path).resolve()
    out_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = out_file.with_name(f".{out_file.name}.tmp")
    warnings: List[str] = []
    visual_set = set(int(p) for p in visual_pages)

    if not batch_paths:
        return False, ["Falla de ensamblaje: no se recibieron lotes verificados para reconstruir el PDF."]

    out_doc = pymupdf.open()
    try:
        for bp in batch_paths:
            bdoc = pymupdf.open(bp)
            try:
                out_doc.insert_pdf(bdoc)
            finally:
                bdoc.close()
            gc.collect()

        if len(out_doc) != expected_pages:
            return False, [
                f"Falla de ensamblaje: el documento reconstruido tiene {len(out_doc)} página(s) "
                f"en lugar de {expected_pages}."
            ]

        for out_page in out_doc:
            for annot in list(out_page.annots() or []):
                out_page.delete_annot(annot)

        out_doc.scrub(
            attached_files=True,
            embedded_files=True,
            javascript=True,
            metadata=True,
            xml_metadata=True,
            thumbnails=True,
            hidden_text=True,
            remove_links=True,
            reset_fields=True,
            reset_responses=True,
            clean_pages=True,
        )
        out_doc.save(str(tmp_file), garbage=4, deflate=True, clean=True)
        os.replace(tmp_file, out_file)
    except Exception:
        if tmp_file.exists():
            try:
                tmp_file.unlink()
            except OSError:
                pass
        if out_file.exists():
            try:
                out_file.unlink()
            except OSError:
                pass
        raise
    finally:
        out_doc.close()
        gc.collect()

    # Final independent structural verification on the assembled output file.
    passed = True
    vdoc = pymupdf.open(str(out_file))
    try:
        if len(vdoc) != expected_pages:
            passed = False
            warnings.append("Falla de verificación final: el conteo de páginas del PDF ensamblado no coincide.")
        if vdoc.embfile_count() > 0:
            passed = False
            warnings.append("Falla de verificación final: el PDF ensamblado contiene archivos adjuntos.")
        meta_norm = _norm(" ".join(str(v) for v in (vdoc.metadata or {}).values() if v))
        meta_digits = _digit_runs(meta_norm)
        for ent in selected_entities:
            if VisualRedactionVerifier._entity_present_in_text(ent, meta_norm, meta_digits):
                passed = False
                warnings.append("Falla de verificación final: un dato seleccionado persiste en los metadatos.")
                break

        for idx, vpage in enumerate(vdoc):
            pno = idx + 1
            if list(vpage.annots() or []) or list(vpage.widgets() or []):
                passed = False
                warnings.append(f"Falla de verificación final en página {pno}: persisten anotaciones o formularios.")
                break
            raw_text = (vpage.get_text("text") or "").strip()
            if pno in visual_set:
                if raw_text:
                    passed = False
                    warnings.append(
                        f"Falla de verificación final en página {pno}: persiste capa de texto residual."
                    )
                    break
                page_imgs = vpage.get_images(full=False) or []
                if len(page_imgs) != 1:
                    passed = False
                    warnings.append(
                        f"Falla de verificación final en página {pno}: estructura de imágenes inesperada ({len(page_imgs)})."
                    )
                    break
            elif raw_text:
                norm_text = _norm(raw_text)
                digits_text = _digit_runs(raw_text)
                for ent in selected_entities:
                    if VisualRedactionVerifier._entity_present_in_text(ent, norm_text, digits_text):
                        passed = False
                        warnings.append(
                            f"Falla de verificación final en página digital {pno}: un valor de categoría "
                            f"{ent.category.value} aún es extraíble."
                        )
                        break
    finally:
        vdoc.close()

    if not passed and out_file.exists():
        try:
            out_file.unlink()
        except OSError:
            pass

    ops_log.info("op=assemble_pdf passed=%s pages=%d batches=%d", passed, expected_pages, len(batch_paths))
    return passed, warnings
