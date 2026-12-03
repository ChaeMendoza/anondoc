"""
PDF Engine: intelligent per-page text/OCR extraction, native redaction,
sanitization and residual verification (PyMuPDF).

Runs inside the isolated worker process, never in the API process.
"""
import gc
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pymupdf

from anondoc.config import AppConfig
from anondoc.domain.entities import (
    AnonymizationStrategy,
    BoundingBox,
    ContentOrigin,
    ExtractedRegion,
    OCRResult,
    PIIEntity,
    PageClassification,
    PageOCRReport,
    PageOCRStatus,
)
from anondoc.domain.interfaces import IDocumentAnonymizer, IDocumentExtractor, IOCRProvider
from anondoc.infrastructure.anonymization.anonymizer import AnonymizationStrategyEngine
from anondoc.infrastructure.ocr.coordinates import (
    bbox_overlap_ratio,
    compute_safe_render_dpi,
    image_bbox_to_pdf_bbox,
)
from anondoc.infrastructure.ocr.factory import build_ocr_provider
from anondoc.infrastructure.ocr.page_analyzer import PageAnalyzer

_UNREDACTABLE_CLASSIFICATIONS = {
    PageClassification.SCANNED,
    PageClassification.EXISTING_OCR,
    PageClassification.MIXED,
    PageClassification.UNREADABLE,
}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def _alnum_count(text: str) -> int:
    return sum(1 for c in text if c.isalnum())


class PDFEngine(IDocumentExtractor, IDocumentAnonymizer):
    """Handles per-page digital/OCR extraction and native stream redaction for PDF documents."""

    def __init__(
        self,
        ocr_provider: Optional[IOCRProvider] = None,
        ocr_config: Optional[Dict[str, Any]] = None,
    ):
        self._ocr_provider = ocr_provider
        defaults = AppConfig.ocr_settings()
        if ocr_config:
            defaults.update({k: v for k, v in ocr_config.items() if v is not None})
        self._ocr_config = defaults
        self.last_ocr_summary: Optional[Dict[str, Any]] = None
        self.last_limitations: List[str] = []

    def _get_ocr_provider(self) -> IOCRProvider:
        if self._ocr_provider is None:
            self._ocr_provider = build_ocr_provider(
                engine=self._ocr_config.get("engine"),
                language=self._ocr_config.get("language"),
                threads=self._ocr_config.get("threads"),
                timeout_seconds=self._ocr_config.get("page_timeout_seconds"),
                confidence_threshold=self._ocr_config.get("confidence_threshold"),
            )
        return self._ocr_provider

    # ------------------------------------------------------------------ extraction
    def extract_text_and_blocks(self, file_path: str) -> List[Dict[str, Any]]:
        """IDocumentExtractor entrypoint; returns normalized page blocks (native + OCR)."""
        extracted = self.extract_document(file_path)
        return extracted["blocks"]

    def extract_document(self, file_path: str) -> Dict[str, Any]:
        """
        Extracts text blocks page-by-page using structural classification and selective local OCR.
        Returns {"blocks": [...], "ocr_summary": {...}, "limitations": [...]}.
        """
        doc = pymupdf.open(file_path)
        blocks_result: List[Dict[str, Any]] = []
        page_reports: List[PageOCRReport] = []

        ocr_enabled = bool(self._ocr_config.get("enabled", True))
        target_dpi = int(self._ocr_config.get("dpi", 200))
        max_pixels = int(self._ocr_config.get("max_pixels_per_page", 16_000_000))
        page_timeout = float(self._ocr_config.get("page_timeout_seconds", 20))
        conf_threshold = float(self._ocr_config.get("confidence_threshold", 0.65))
        min_readable_conf = float(self._ocr_config.get("min_readable_confidence", 0.25))
        language = str(self._ocr_config.get("language", "spa"))
        max_chars = AppConfig.MAX_TEXT_BLOCK_CHARS

        engine_used = str(self._ocr_config.get("engine", "tesseract"))
        provider_checked = False
        provider_available = False

        try:
            for page_idx in range(len(doc)):
                page_num = page_idx + 1
                page = doc[page_idx]
                classification, metrics, reason = PageAnalyzer.analyze_page(page, page_num)

                # Case 1: Native digital text page -> NO rendering, NO OCR
                if classification == PageClassification.DIGITAL:
                    page_text = (page.get_text("text") or "").strip()[:max_chars]
                    regions = self._extract_native_regions(page, page_text, page_num, ContentOrigin.NATIVE_TEXT)
                    if page_text:
                        blocks_result.append({
                            "text": page_text,
                            "page_or_section": str(page_num),
                            "metadata": {
                                "page_index": page_idx,
                                "page_number": page_num,
                                "is_scanned": False,
                                "classification": classification.value,
                                "content_origin": ContentOrigin.NATIVE_TEXT.value,
                                "ocr_applied": False,
                                "ocr_low_confidence": False,
                                "ocr_average_confidence": None,
                                "regions": [r.to_dict() for r in regions],
                            },
                        })
                    page_reports.append(
                        PageOCRReport(
                            page_number=page_num,
                            classification=classification.value,
                            status=PageOCRStatus.DIGITAL.value,
                            origin=ContentOrigin.NATIVE_TEXT.value,
                            requires_ocr=False,
                            ocr_applied=False,
                            average_confidence=None,
                            needs_manual_review=False,
                            has_visual_content=False,
                            reason=reason,
                        )
                    )
                    continue

                # Case 2: Page already has a usable invisible OCR layer -> reuse without re-running OCR
                if classification == PageClassification.EXISTING_OCR:
                    page_text = (page.get_text("text") or "").strip()[:max_chars]
                    regions = self._extract_native_regions(page, page_text, page_num, ContentOrigin.OCR)
                    if page_text:
                        blocks_result.append({
                            "text": page_text,
                            "page_or_section": str(page_num),
                            "metadata": {
                                "page_index": page_idx,
                                "page_number": page_num,
                                "is_scanned": True,
                                "classification": classification.value,
                                "content_origin": ContentOrigin.OCR.value,
                                "ocr_applied": False,
                                "ocr_layer_preexisting": True,
                                "ocr_low_confidence": False,
                                "ocr_average_confidence": None,
                                "regions": [r.to_dict() for r in regions],
                            },
                        })
                    page_reports.append(
                        PageOCRReport(
                            page_number=page_num,
                            classification=classification.value,
                            status=PageOCRStatus.EXISTING_OCR.value,
                            origin=ContentOrigin.OCR.value,
                            requires_ocr=False,
                            ocr_applied=False,
                            average_confidence=None,
                            needs_manual_review=True,
                            has_visual_content=True,
                            reason=reason,
                        )
                    )
                    continue

                # Case 3: Empty page -> skip OCR completely
                if classification == PageClassification.EMPTY:
                    page_reports.append(
                        PageOCRReport(
                            page_number=page_num,
                            classification=classification.value,
                            status=PageOCRStatus.EMPTY.value,
                            origin=None,
                            requires_ocr=False,
                            ocr_applied=False,
                            average_confidence=None,
                            needs_manual_review=False,
                            has_visual_content=False,
                            reason=reason,
                        )
                    )
                    continue

                # Case 4: SCANNED or MIXED page -> requires OCR
                native_text = ""
                native_regions: List[ExtractedRegion] = []
                if classification == PageClassification.MIXED:
                    native_text = (page.get_text("text") or "").strip()[:max_chars]
                    native_regions = self._extract_native_regions(page, native_text, page_num, ContentOrigin.NATIVE_TEXT)

                # Render single page in grayscale with bounded pixel budget, then release pixmap immediately.
                rect = page.rect
                safe_dpi = compute_safe_render_dpi(
                    page_width_pts=float(rect.width),
                    page_height_pts=float(rect.height),
                    target_dpi=target_dpi,
                    max_pixels=max_pixels,
                )
                mat = pymupdf.Matrix(safe_dpi / 72.0, safe_dpi / 72.0)
                pix = page.get_pixmap(matrix=mat, colorspace=pymupdf.csGRAY, alpha=False)
                img_w, img_h = int(pix.width), int(pix.height)
                is_blank_scan, _ = PageAnalyzer.analyze_rendered_blankness(pix.samples, img_w, img_h)

                if is_blank_scan and classification == PageClassification.SCANNED:
                    del pix
                    gc.collect()
                    page_reports.append(
                        PageOCRReport(
                            page_number=page_num,
                            classification=PageClassification.EMPTY.value,
                            status=PageOCRStatus.EMPTY.value,
                            origin=None,
                            requires_ocr=False,
                            ocr_applied=False,
                            average_confidence=None,
                            needs_manual_review=False,
                            has_visual_content=False,
                            reason="La imagen escaneada está en blanco (sin contenido textual detectable).",
                        )
                    )
                    continue

                if not ocr_enabled:
                    del pix
                    gc.collect()
                    if native_text:
                        blocks_result.append(
                            self._build_native_fallback_block(page_idx, page_num, classification, native_text, native_regions)
                        )
                    page_reports.append(
                        PageOCRReport(
                            page_number=page_num,
                            classification=classification.value,
                            status=PageOCRStatus.OCR_REQUIRED_UNAVAILABLE.value,
                            origin=ContentOrigin.NATIVE_TEXT.value if native_text else None,
                            requires_ocr=True,
                            ocr_applied=False,
                            average_confidence=None,
                            needs_manual_review=True,
                            has_visual_content=True,
                            reason="La página requiere OCR, pero el motor OCR local está desactivado en la configuración.",
                        )
                    )
                    continue

                provider = self._get_ocr_provider()
                engine_used = provider.name
                if not provider_checked:
                    provider_available = bool(provider.is_available())
                    provider_checked = True

                if not provider_available:
                    del pix
                    gc.collect()
                    if native_text:
                        blocks_result.append(
                            self._build_native_fallback_block(page_idx, page_num, classification, native_text, native_regions)
                        )
                    page_reports.append(
                        PageOCRReport(
                            page_number=page_num,
                            classification=classification.value,
                            status=PageOCRStatus.OCR_REQUIRED_UNAVAILABLE.value,
                            origin=ContentOrigin.NATIVE_TEXT.value if native_text else None,
                            requires_ocr=True,
                            ocr_applied=False,
                            average_confidence=None,
                            needs_manual_review=True,
                            has_visual_content=True,
                            reason=(
                                f"La página requiere OCR, pero el motor local ({engine_used}) "
                                "no está disponible en el entorno."
                            ),
                        )
                    )
                    continue

                png_bytes = pix.tobytes("png")
                del pix
                gc.collect()

                page_x0, page_y0 = float(rect.x0), float(rect.y0)
                page_w, page_h = float(rect.width), float(rect.height)

                def _transform_bbox(
                    x0_px: float,
                    y0_px: float,
                    x1_px: float,
                    y1_px: float,
                    _iw: int = img_w,
                    _ih: int = img_h,
                    _px0: float = page_x0,
                    _py0: float = page_y0,
                    _pw: float = page_w,
                    _ph: float = page_h,
                ) -> BoundingBox:
                    return image_bbox_to_pdf_bbox(
                        x0_px=x0_px,
                        y0_px=y0_px,
                        x1_px=x1_px,
                        y1_px=y1_px,
                        image_width=_iw,
                        image_height=_ih,
                        page_rect_x0=_px0,
                        page_rect_y0=_py0,
                        page_rect_width=_pw,
                        page_rect_height=_ph,
                    )

                try:
                    ocr_result = provider.recognize_image(
                        image_bytes=png_bytes,
                        page_number=page_num,
                        image_width=img_w,
                        image_height=img_h,
                        page_width_pts=page_w,
                        page_height_pts=page_h,
                        render_dpi=safe_dpi,
                        language=language,
                        timeout_seconds=page_timeout,
                        coord_transformer=_transform_bbox,
                    )
                except Exception:  # noqa: BLE001 - isolate page OCR failure
                    ocr_result = OCRResult(
                        page_number=page_num,
                        engine=engine_used,
                        language=language,
                        render_dpi=safe_dpi,
                        image_width=img_w,
                        image_height=img_h,
                        page_width_pts=page_w,
                        page_height_pts=page_h,
                        error="ocr_unexpected_error",
                    )
                finally:
                    del png_bytes
                    gc.collect()

                # Handle OCR execution error / timeout on this page without aborting other pages
                if ocr_result.error:
                    if native_text:
                        blocks_result.append(
                            self._build_native_fallback_block(page_idx, page_num, classification, native_text, native_regions)
                        )
                    err_reason = (
                        "El reconocimiento OCR excedió el tiempo límite en esta página; requiere revisión manual."
                        if ocr_result.error == "ocr_timeout"
                        else "Error durante el reconocimiento OCR en esta página; requiere revisión manual."
                    )
                    page_reports.append(
                        PageOCRReport(
                            page_number=page_num,
                            classification=classification.value,
                            status=PageOCRStatus.OCR_ERROR.value,
                            origin=ContentOrigin.NATIVE_TEXT.value if native_text else None,
                            requires_ocr=True,
                            ocr_applied=False,
                            average_confidence=None,
                            needs_manual_review=True,
                            has_visual_content=True,
                            reason=err_reason,
                        )
                    )
                    continue

                ocr_text_clean = (ocr_result.text or "").strip()
                avg_conf = ocr_result.average_confidence
                ocr_alnum = _alnum_count(ocr_text_clean)

                # Unreadable / illegible scan
                if ocr_alnum == 0 or (
                    avg_conf is not None and avg_conf < min_readable_conf and ocr_alnum < 6
                ):
                    if native_text:
                        blocks_result.append(
                            self._build_native_fallback_block(page_idx, page_num, classification, native_text, native_regions)
                        )
                    page_reports.append(
                        PageOCRReport(
                            page_number=page_num,
                            classification=PageClassification.UNREADABLE.value,
                            status=PageOCRStatus.UNREADABLE.value,
                            origin=ContentOrigin.NATIVE_TEXT.value if native_text else None,
                            requires_ocr=True,
                            ocr_applied=True,
                            average_confidence=avg_conf,
                            needs_manual_review=True,
                            has_visual_content=True,
                            reason="No se pudo recuperar texto legible de la imagen escaneada (posible baja calidad); requiere revisión manual.",
                        )
                    )
                    continue

                # Combine native text + non-overlapping OCR regions for MIXED pages (1 block per page!)
                if classification == PageClassification.MIXED and native_text:
                    final_text, final_regions = self._combine_mixed_page(
                        native_text=native_text,
                        native_regions=native_regions,
                        native_line_bboxes=metrics.native_line_bboxes,
                        ocr_result=ocr_result,
                        max_chars=max_chars,
                    )
                    block_origin = ContentOrigin.OCR.value
                else:
                    final_text = ocr_text_clean[:max_chars]
                    final_regions = [r for r in ocr_result.regions if r.char_end <= len(final_text)]
                    block_origin = ContentOrigin.OCR.value

                is_low_conf = bool(
                    ocr_result.low_confidence or (avg_conf is not None and avg_conf < conf_threshold)
                )
                status = (
                    PageOCRStatus.OCR_LOW_CONFIDENCE.value
                    if is_low_conf
                    else PageOCRStatus.OCR_PROCESSED.value
                )
                page_reason = (
                    f"OCR ejecutado con baja confianza ({int(round((avg_conf or 0.0) * 100))}%); requiere revisión manual obligatoria."
                    if is_low_conf
                    else f"Texto reconocido localmente mediante OCR ({engine_used}, {safe_dpi} DPI)."
                )

                if final_text:
                    blocks_result.append({
                        "text": final_text,
                        "page_or_section": str(page_num),
                        "metadata": {
                            "page_index": page_idx,
                            "page_number": page_num,
                            "is_scanned": True,
                            "classification": classification.value,
                            "content_origin": block_origin,
                            "ocr_applied": True,
                            "ocr_engine": ocr_result.engine,
                            "ocr_language": ocr_result.language,
                            "ocr_dpi": ocr_result.render_dpi,
                            "ocr_low_confidence": is_low_conf,
                            "ocr_average_confidence": avg_conf,
                            "image_dimensions": {"width": img_w, "height": img_h},
                            "page_dimensions_pts": {
                                "x0": page_x0,
                                "y0": page_y0,
                                "width": page_w,
                                "height": page_h,
                            },
                            "regions": [r.to_dict() for r in final_regions],
                        },
                    })

                page_reports.append(
                    PageOCRReport(
                        page_number=page_num,
                        classification=classification.value,
                        status=status,
                        origin=ContentOrigin.OCR.value,
                        requires_ocr=True,
                        ocr_applied=True,
                        average_confidence=avg_conf,
                        needs_manual_review=is_low_conf,
                        has_visual_content=True,
                        reason=page_reason,
                    )
                )
        finally:
            doc.close()

        ocr_summary, limitations = self._build_ocr_summary(
            page_reports=page_reports,
            ocr_enabled=ocr_enabled,
            engine=engine_used,
            language=language,
        )
        self.last_ocr_summary = ocr_summary
        self.last_limitations = limitations
        return {
            "blocks": blocks_result,
            "ocr_summary": ocr_summary,
            "limitations": limitations,
        }

    @staticmethod
    def _extract_native_regions(
        page,
        page_text: str,
        page_number: int,
        origin: ContentOrigin,
    ) -> List[ExtractedRegion]:
        """Builds word-level ExtractedRegions in pdf_points mapped to offsets inside page_text."""
        if not page_text:
            return []
        try:
            words = page.get_text("words") or []
        except Exception:  # noqa: BLE001
            return []

        regions: List[ExtractedRegion] = []
        cursor = 0
        text_len = len(page_text)
        for item in words:
            if len(item) < 7:
                continue
            x0, y0, x1, y1, word, _blk, line_no = item[:7]
            word_str = str(word)
            if not word_str:
                continue
            pos = page_text.find(word_str, cursor)
            if pos == -1:
                continue
            end = pos + len(word_str)
            if end > text_len:
                continue
            cursor = end
            regions.append(
                ExtractedRegion(
                    text=word_str,
                    page_number=page_number,
                    origin=origin,
                    pdf_bbox=BoundingBox(
                        x0=float(x0),
                        y0=float(y0),
                        x1=float(x1),
                        y1=float(y1),
                        coord_space="pdf_points",
                    ),
                    image_bbox=None,
                    confidence=1.0 if origin == ContentOrigin.NATIVE_TEXT else None,
                    char_start=pos,
                    char_end=end,
                    line_index=int(line_no),
                )
            )
        return regions

    @staticmethod
    def _build_native_fallback_block(
        page_idx: int,
        page_num: int,
        classification: PageClassification,
        native_text: str,
        native_regions: List[ExtractedRegion],
    ) -> Dict[str, Any]:
        return {
            "text": native_text,
            "page_or_section": str(page_num),
            "metadata": {
                "page_index": page_idx,
                "page_number": page_num,
                "is_scanned": True,
                "classification": classification.value,
                "content_origin": ContentOrigin.NATIVE_TEXT.value,
                "ocr_applied": False,
                "ocr_low_confidence": False,
                "ocr_average_confidence": None,
                "regions": [r.to_dict() for r in native_regions],
            },
        }

    @staticmethod
    def _combine_mixed_page(
        native_text: str,
        native_regions: List[ExtractedRegion],
        native_line_bboxes: List[BoundingBox],
        ocr_result: OCRResult,
        max_chars: int,
    ) -> Tuple[str, List[ExtractedRegion]]:
        """
        Merges native text and non-overlapping OCR regions into a single normalized page block,
        eliminating duplicated lines/headers so downstream PII detectors never double-report entities.
        """
        native_norm_lines = {_norm(ln) for ln in native_text.splitlines() if ln.strip()}
        kept_by_line: Dict[int, List[ExtractedRegion]] = {}
        line_order: List[int] = []

        for reg in ocr_result.regions:
            overlaps_native = any(
                bbox_overlap_ratio(reg.pdf_bbox, nb) >= 0.50
                for nb in native_line_bboxes
            )
            if overlaps_native:
                continue
            lidx = reg.line_index if reg.line_index is not None else -1
            if lidx not in kept_by_line:
                line_order.append(lidx)
                kept_by_line[lidx] = []
            kept_by_line[lidx].append(reg)

        parts = [native_text]
        combined_regions: List[ExtractedRegion] = list(native_regions)
        cursor = len(native_text)
        line_offset = (max((r.line_index or 0 for r in native_regions), default=-1) + 1)

        for rel_idx, lidx in enumerate(line_order):
            line_regs = kept_by_line[lidx]
            line_str = " ".join(r.text for r in line_regs).strip()
            if not line_str or _norm(line_str) in native_norm_lines:
                continue
            if cursor + 1 + len(line_str) > max_chars:
                break
            parts.append("\n")
            cursor += 1
            for w_idx, reg in enumerate(line_regs):
                if w_idx > 0:
                    parts.append(" ")
                    cursor += 1
                start = cursor
                parts.append(reg.text)
                cursor += len(reg.text)
                combined_regions.append(
                    ExtractedRegion(
                        text=reg.text,
                        page_number=reg.page_number,
                        origin=ContentOrigin.OCR,
                        pdf_bbox=reg.pdf_bbox,
                        image_bbox=reg.image_bbox,
                        confidence=reg.confidence,
                        char_start=start,
                        char_end=cursor,
                        line_index=line_offset + rel_idx,
                    )
                )

        return "".join(parts), combined_regions

    @staticmethod
    def _build_ocr_summary(
        page_reports: List[PageOCRReport],
        ocr_enabled: bool,
        engine: str,
        language: str,
    ) -> Tuple[Dict[str, Any], List[str]]:
        digital_pages = [p.page_number for p in page_reports if p.status == PageOCRStatus.DIGITAL.value]
        existing_ocr_pages = [p.page_number for p in page_reports if p.status == PageOCRStatus.EXISTING_OCR.value]
        ocr_processed_pages = [p.page_number for p in page_reports if p.status == PageOCRStatus.OCR_PROCESSED.value]
        ocr_low_conf_pages = [p.page_number for p in page_reports if p.status == PageOCRStatus.OCR_LOW_CONFIDENCE.value]
        ocr_unavail_pages = [p.page_number for p in page_reports if p.status == PageOCRStatus.OCR_REQUIRED_UNAVAILABLE.value]
        ocr_error_pages = [p.page_number for p in page_reports if p.status == PageOCRStatus.OCR_ERROR.value]
        empty_pages = [p.page_number for p in page_reports if p.status == PageOCRStatus.EMPTY.value]
        unreadable_pages = [p.page_number for p in page_reports if p.status == PageOCRStatus.UNREADABLE.value]
        manual_review_pages = [p.page_number for p in page_reports if p.needs_manual_review]
        visual_pages = [p.page_number for p in page_reports if p.has_visual_content]

        is_mixed_document = bool(digital_pages and visual_pages)
        visual_redaction_blocked = bool(visual_pages)

        limitations: List[str] = []
        ocr_used_pages = sorted(set(ocr_processed_pages + ocr_low_conf_pages))
        if ocr_used_pages:
            limitations.append(
                f"Se aplicó reconocimiento OCR local ({engine}) en {len(ocr_used_pages)} página(s) "
                f"({', '.join(str(p) for p in ocr_used_pages)})."
            )
        if existing_ocr_pages:
            limitations.append(
                f"Se reutilizó una capa de texto OCR preexistente en la(s) página(s) "
                f"{', '.join(str(p) for p in existing_ocr_pages)} sin re-ejecutar OCR."
            )
        if ocr_low_conf_pages:
            limitations.append(
                f"OCR con baja confianza en la(s) página(s) {', '.join(str(p) for p in ocr_low_conf_pages)}: "
                "los resultados no deben considerarse verificados; se requiere revisión manual."
            )
        if ocr_unavail_pages:
            limitations.append(
                f"La(s) página(s) {', '.join(str(p) for p in ocr_unavail_pages)} requieren OCR pero el motor local "
                "no estuvo disponible; revise manualmente el documento."
            )
        if ocr_error_pages:
            limitations.append(
                f"El motor OCR presentó errores o tiempo excedido en la(s) página(s) "
                f"{', '.join(str(p) for p in ocr_error_pages)}; se requiere revisión manual."
            )
        if unreadable_pages:
            limitations.append(
                f"La(s) página(s) {', '.join(str(p) for p in unreadable_pages)} contienen imágenes ilegibles o de muy baja calidad; "
                "se requiere revisión manual."
            )
        if visual_redaction_blocked:
            limitations.append(
                "SEGURIDAD FASE 1 — ANONIMIZACIÓN VISUAL NO DISPONIBLE: "
                f"La(s) página(s) {', '.join(str(p) for p in visual_pages)} contienen imágenes escaneadas. "
                "El OCR permite detectar y revisar datos personales, pero la redacción irreversible sobre imágenes aún no está "
                "implementada; por seguridad, AnonDoc bloquea la exportación anonimizada de este documento."
            )

        summary = {
            "ocr_enabled": ocr_enabled,
            "engine": engine,
            "language": language,
            "total_pages": len(page_reports),
            "digital_pages": digital_pages,
            "existing_ocr_pages": existing_ocr_pages,
            "ocr_processed_pages": ocr_processed_pages,
            "ocr_low_confidence_pages": ocr_low_conf_pages,
            "ocr_required_unavailable_pages": ocr_unavail_pages,
            "ocr_error_pages": ocr_error_pages,
            "empty_pages": empty_pages,
            "unreadable_pages": unreadable_pages,
            "pages_requiring_manual_review": manual_review_pages,
            "scanned_or_visual_pages": visual_pages,
            "is_mixed_document": is_mixed_document,
            "visual_redaction_blocked": visual_redaction_blocked,
            "pages": [p.to_dict() for p in page_reports],
        }
        return summary, limitations

    # ------------------------------------------------------------------ anonymization
    def anonymize(
        self,
        input_path: str,
        output_path: str,
        entities: List[PIIEntity],
        strategy: AnonymizationStrategy,
        pseudonym_map: Dict[str, str],
        custom_placeholder: str = None,
    ) -> Tuple[bool, List[str]]:
        """
        Redacts every occurrence of each selected entity on every page, strips
        active/attached content and metadata, then verifies the saved file.

        Fail-closed security guard (Phase 1): refuses to report safe anonymization
        for PDFs containing scanned/image-based pages or OCR-derived entities because
        visual image redaction is not yet implemented.
        """
        warnings: List[str] = []
        category_counters: Dict[str, int] = {}
        selected = [e for e in entities if e.selected and e.original_text.strip()]
        out_file = Path(output_path).resolve()
        out_file.parent.mkdir(parents=True, exist_ok=True)

        doc = pymupdf.open(input_path)
        try:
            # Defense-in-depth safety guard: never claim a scanned PDF is safely anonymized in Phase 1.
            scanned_pages: List[int] = []
            for idx, page in enumerate(doc):
                cls, _, _ = PageAnalyzer.analyze_page(page, idx + 1)
                if cls in _UNREDACTABLE_CLASSIFICATIONS:
                    scanned_pages.append(idx + 1)

            has_ocr_entities = any(
                getattr(e, "content_origin", ContentOrigin.NATIVE_TEXT.value) == ContentOrigin.OCR.value
                for e in selected
            )
            if scanned_pages or has_ocr_entities:
                pages_label = ", ".join(str(p) for p in scanned_pages) if scanned_pages else "con origen OCR"
                return False, [
                    f"Anonimización bloqueada por seguridad: las páginas ({pages_label}) contienen imágenes escaneadas "
                    "o texto OCR cuya redacción visual irreversible aún no está disponible en esta fase."
                ]

            located = set()
            for page in doc:
                page_text_norm = _norm(page.get_text("text"))
                for entity in selected:
                    orig = entity.original_text.strip()
                    norm_orig = re.sub(r"\s+", " ", orig).strip()
                    dehyph = re.sub(r"-\s+", "", orig).strip()
                    if not norm_orig or (norm_orig.lower() not in page_text_norm and dehyph.lower() not in page_text_norm):
                        continue
                    candidates = list(dict.fromkeys([
                        orig,
                        orig.upper(),
                        orig.lower(),
                        orig.title(),
                        norm_orig,
                        norm_orig.upper(),
                        norm_orig.lower(),
                        norm_orig.title(),
                        dehyph,
                        dehyph.upper(),
                        dehyph.lower(),
                        dehyph.title(),
                    ]))
                    rects = []
                    seen_rects = set()
                    for cand in candidates:
                        if cand:
                            for r in page.search_for(cand):
                                key = (round(r.x0, 2), round(r.y0, 2), round(r.x1, 2), round(r.y1, 2))
                                if key not in seen_rects:
                                    seen_rects.add(key)
                                    rects.append(r)
                    if not rects:
                        continue
                    located.add(entity.id)
                    replacement = AnonymizationStrategyEngine.generate_replacement(
                        entity=entity,
                        strategy=strategy,
                        pseudonym_map=pseudonym_map,
                        category_counters=category_counters,
                        custom_placeholder=custom_placeholder,
                    )
                    for r in rects:
                        page.add_redact_annot(
                            r,
                            text=replacement,
                            fontname="helv",
                            fontsize=8,
                            align=pymupdf.TEXT_ALIGN_CENTER,
                            fill=(0.95, 0.95, 0.95),
                            text_color=(0.1, 0.1, 0.1),
                        )
                page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE)

            missing = sum(1 for e in selected if e.id not in located)
            if missing:
                warnings.append(
                    f"{missing} entidad(es) seleccionada(s) no se localizaron en la capa de texto "
                    "(pueden estar en imágenes o divididas entre líneas); revise el resultado."
                )

            for page in doc:
                for annot in list(page.annots() or []):
                    page.delete_annot(annot)

            # Remove attachments, JavaScript, form data, thumbnails, XMP/metadata, links and hidden text.
            doc.scrub(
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
            doc.save(str(out_file), garbage=4, deflate=True, clean=True)
        finally:
            doc.close()

        passed, residual = self.verify_redacted_pdf(str(out_file), selected)
        warnings.extend(residual)
        return passed, warnings

    @staticmethod
    def verify_redacted_pdf(pdf_path: str, redacted_entities: List[PIIEntity]) -> Tuple[bool, List[str]]:
        """Fails if any selected value is still extractable or if attachments/annotations/metadata remain."""
        doc = pymupdf.open(pdf_path)
        warnings: List[str] = []
        passed = True
        targets = [(e, _norm(e.original_text)) for e in redacted_entities if e.original_text.strip()]

        try:
            for page_num, page in enumerate(doc, start=1):
                texts = [_norm(page.get_text("text"))]
                for annot in page.annots() or []:
                    texts.append(_norm(annot.info.get("content", "") or ""))
                page_text = " | ".join(texts)
                for entity, orig in targets:
                    if orig and orig in page_text:
                        passed = False
                        warnings.append(
                            f"Falla de verificación en la página {page_num}: un valor de categoría "
                            f"{entity.category.value} aún es extraíble."
                        )
            if doc.embfile_count() > 0:
                passed = False
                warnings.append("Falla de verificación: el resultado aún contiene archivos adjuntos.")
            meta = " ".join(str(v) for v in (doc.metadata or {}).values() if v)
            for entity, orig in targets:
                if orig and orig in _norm(meta):
                    passed = False
                    warnings.append("Falla de verificación: un valor seleccionado persiste en los metadatos.")
        finally:
            doc.close()

        return passed, warnings
