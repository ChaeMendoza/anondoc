"""
Multi-signal PDF page classifier for intelligent per-page OCR routing.

Conservative / fail-closed raster detection:
- Aggregates tiled/stripped scans (horizontal or vertical strips) before checking coverage.
- Detects small cropped raster images on textless pages (preventing empty-page bypasses).
- Detects full-page raster backgrounds overlaid with digital text as MIXED.
- Recognizes and reuses pre-existing invisible OCR layers (render mode 3 / GlyphLessFont).
- Avoids confusing short digital pages (titles, annexes) with scanned pages.
"""
import re
from dataclasses import dataclass, field
from typing import List, Tuple

import pymupdf

from anondoc.domain.entities import BoundingBox, PageClassification

_WORD_RE = re.compile(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9]{2,}")

# Justified structural thresholds:
# - MIN_AGGREGATE_SCAN_COVERAGE: union raster coverage on a textless page required to classify
#   as SCANNED (0.5% catches small cropped IDs/slips and aggregated horizontal/vertical strips).
# - SUBSTANTIAL_IMAGE_COVERAGE: union raster coverage suggesting a full/half-page scanned background (55%).
# - FULL_SCAN_MIXED_COVERAGE: dominant raster background when minimal digital headers/footers exist (65%).
# - FULL_BACKGROUND_COVERAGE / FULL_BACKGROUND_SINGLE_COVERAGE: full-page raster background overlaid with
#   digital text (e.g. filled scanned form or certificate template) -> MIXED (fail-closed).
# - INVISIBLE_TEXT_OCR_RATIO: fraction of characters drawn with PDF render mode 3 (invisible text),
#   characteristic of pre-existing OCR layers produced by OCRmyPDF/Acrobat/Tesseract/ABBYY.
# - MIN_STRIP_LONG_PX / MIN_STRIP_SHORT_PX: minimum dimensions for an individual strip/tile so
#   scanner strips (e.g. 1654x16 or 16x2339) are aggregated while 1x1/8x8 spacers are ignored.
# - MIN_MEANINGFUL_IMG_LONG_PX / MIN_MEANINGFUL_IMG_SHORT_PX: minimum dimensions for a single
#   cropped image on a textless page to be considered potentially text-bearing.
MIN_AGGREGATE_SCAN_COVERAGE = 0.005
SUBSTANTIAL_IMAGE_COVERAGE = 0.55
FULL_SCAN_MIXED_COVERAGE = 0.65
FULL_BACKGROUND_COVERAGE = 0.85
FULL_BACKGROUND_SINGLE_COVERAGE = 0.80
INVISIBLE_TEXT_OCR_RATIO = 0.70
MIN_PRINTABLE_RATIO = 0.75
GARBLED_PRINTABLE_RATIO = 0.50

MIN_STRIP_LONG_PX = 48
MIN_STRIP_SHORT_PX = 4
MIN_MEANINGFUL_IMG_LONG_PX = 60
MIN_MEANINGFUL_IMG_SHORT_PX = 20
MIN_BACKGROUND_DIM_PX = 400

# Thresholds for distinguishing a digital page with a small figure vs a scan with a stamped header/footer.
MIXED_MAX_NATIVE_ALNUM = 60
MIXED_MAX_NATIVE_WORDS = 10
MIN_EXISTING_OCR_ALNUM = 10
MIN_EXISTING_OCR_WORDS = 2


@dataclass
class PageMetrics:
    """Structural metrics extracted from a single PyMuPDF page without rendering."""
    page_number: int
    page_area: float = 0.0
    char_count: int = 0
    alnum_count: int = 0
    word_count: int = 0
    printable_ratio: float = 1.0
    invisible_text_ratio: float = 0.0
    has_glyphless_font: bool = False
    image_count: int = 0
    substantial_image_count: int = 0
    image_coverage_ratio: float = 0.0
    max_image_coverage: float = 0.0
    max_image_dim_px: int = 0
    has_meaningful_raster: bool = False
    drawing_count: int = 0
    native_line_bboxes: List[BoundingBox] = field(default_factory=list)


class PageAnalyzer:
    """Classifies individual PDF pages using text, font/render-mode, and aggregated raster-image signals."""

    @staticmethod
    def _compute_text_signals(page) -> Tuple[int, int, int, float, float, bool, List[BoundingBox]]:
        raw_text = page.get_text("text") or ""
        non_ws = [c for c in raw_text if not c.isspace()]
        char_count = len(non_ws)
        alnum_count = sum(1 for c in non_ws if c.isalnum())
        word_count = len(_WORD_RE.findall(raw_text))

        if char_count == 0:
            return 0, 0, 0, 1.0, 0.0, False, []

        bad = sum(1 for c in non_ws if c == "\ufffd" or (ord(c) < 32 and c not in "\t\n\r"))
        printable_ratio = (char_count - bad) / float(char_count)

        invisible_chars = 0
        total_trace_chars = 0
        has_glyphless = False
        try:
            for span in page.get_texttrace() or []:
                n_chars = len(span.get("chars") or ())
                if n_chars <= 0:
                    continue
                total_trace_chars += n_chars
                # PDF text rendering mode 3 = invisible (neither fill nor stroke), used by OCR layers.
                if int(span.get("type", 0)) == 3:
                    invisible_chars += n_chars
                font_name = str(span.get("font", "") or "").lower()
                if "glyphless" in font_name:
                    has_glyphless = True
        except Exception:  # noqa: BLE001
            invisible_chars = 0
            total_trace_chars = 0

        invisible_ratio = (invisible_chars / float(total_trace_chars)) if total_trace_chars > 0 else 0.0

        line_bboxes: List[BoundingBox] = []
        try:
            # Exclude TEXT_PRESERVE_IMAGES so PyMuPDF never decodes raster streams just to inspect text lines.
            text_dict = page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT) or {}
            for blk in text_dict.get("blocks", []):
                if blk.get("type") != 0:
                    continue
                for line in blk.get("lines", []):
                    bbox = line.get("bbox")
                    if bbox and len(bbox) == 4:
                        line_text = "".join(str(s.get("text", "")) for s in line.get("spans", [])).strip()
                        if line_text:
                            line_bboxes.append(
                                BoundingBox(
                                    x0=float(bbox[0]),
                                    y0=float(bbox[1]),
                                    x1=float(bbox[2]),
                                    y1=float(bbox[3]),
                                    coord_space="pdf_points",
                                )
                            )
        except Exception:  # noqa: BLE001
            line_bboxes = []

        return (
            char_count,
            alnum_count,
            word_count,
            printable_ratio,
            invisible_ratio,
            has_glyphless,
            line_bboxes,
        )

    @staticmethod
    def _is_strip_or_raster(w_px: int, h_px: int) -> bool:
        long_side = max(w_px, h_px)
        short_side = min(w_px, h_px)
        return (long_side >= MIN_STRIP_LONG_PX and short_side >= MIN_STRIP_SHORT_PX) or (w_px * h_px >= 1024)

    @staticmethod
    def _is_meaningful_single_image(w_px: int, h_px: int) -> bool:
        long_side = max(w_px, h_px)
        short_side = min(w_px, h_px)
        return long_side >= MIN_MEANINGFUL_IMG_LONG_PX and short_side >= MIN_MEANINGFUL_IMG_SHORT_PX

    @classmethod
    def _compute_image_signals(cls, page) -> Tuple[int, int, float, float, int, bool]:
        """
        Aggregates ALL non-trivial placed images (including horizontal/vertical scan strips,
        overlapping layers and small cropped scans) before evaluating coverage.
        """
        rect = page.rect
        page_area = max(1.0, float(rect.width) * float(rect.height))

        image_count = 0
        raster_count = 0
        max_cov = 0.0
        max_dim_px = 0
        has_meaningful_single = False
        covered_rects: List[Tuple[float, float, float, float]] = []

        try:
            img_infos = page.get_image_info(xrefs=True) or []
        except Exception:  # noqa: BLE001
            img_infos = []

        for info in img_infos:
            image_count += 1
            w_px = int(info.get("width", 0) or 0)
            h_px = int(info.get("height", 0) or 0)
            max_dim_px = max(max_dim_px, w_px, h_px)
            if not cls._is_strip_or_raster(w_px, h_px):
                continue

            bbox = info.get("bbox")
            if not bbox or len(bbox) != 4:
                if cls._is_meaningful_single_image(w_px, h_px):
                    raster_count += 1
                    has_meaningful_single = True
                continue

            x0 = max(rect.x0, float(bbox[0]))
            y0 = max(rect.y0, float(bbox[1]))
            x1 = min(rect.x1, float(bbox[2]))
            y1 = min(rect.y1, float(bbox[3]))
            if x1 <= x0 or y1 <= y0:
                continue

            area = (x1 - x0) * (y1 - y0)
            cov = min(1.0, area / page_area)
            raster_count += 1
            covered_rects.append((x0, y0, x1, y1))
            if cov > max_cov:
                max_cov = cov
            if cls._is_meaningful_single_image(w_px, h_px):
                has_meaningful_single = True

        # Fallback when page references image XObjects without placement metadata (e.g. Form XObjects).
        raw_imgs = page.get_images(full=False) or []
        if image_count == 0 and raw_imgs:
            for img in raw_imgs:
                image_count += 1
                w_px = int(img[2]) if len(img) > 2 else 0
                h_px = int(img[3]) if len(img) > 3 else 0
                max_dim_px = max(max_dim_px, w_px, h_px)
                if cls._is_strip_or_raster(w_px, h_px):
                    raster_count += 1
                    if cls._is_meaningful_single_image(w_px, h_px):
                        has_meaningful_single = True
                        max_cov = max(max_cov, 0.50)

        # Exact geometric union coverage via sweep-line x-intervals (handles overlaps & tiled strips accurately).
        total_cov = cls._union_area(covered_rects) / page_area if covered_rects else max_cov
        total_cov = min(1.0, total_cov)

        # Conservative raster signal: aggregated coverage >= 0.5%, OR meaningful cropped image,
        # OR multiple tiled strips with non-negligible combined coverage.
        has_meaningful_raster = bool(
            total_cov >= MIN_AGGREGATE_SCAN_COVERAGE
            or has_meaningful_single
            or (raster_count >= 2 and total_cov >= 0.002)
        )
        return image_count, raster_count, total_cov, min(1.0, max_cov), max_dim_px, has_meaningful_raster

    @staticmethod
    def _union_area(rects: List[Tuple[float, float, float, float]]) -> float:
        if not rects:
            return 0.0
        xs = sorted({x for r in rects for x in (r[0], r[2])})
        area = 0.0
        for i in range(len(xs) - 1):
            x_left, x_right = xs[i], xs[i + 1]
            if x_right <= x_left:
                continue
            y_intervals = sorted((r[1], r[3]) for r in rects if r[0] <= x_left and r[2] >= x_right)
            if not y_intervals:
                continue
            cur_y0, cur_y1 = y_intervals[0]
            covered_y = 0.0
            for y0, y1 in y_intervals[1:]:
                if y0 <= cur_y1:
                    cur_y1 = max(cur_y1, y1)
                else:
                    covered_y += cur_y1 - cur_y0
                    cur_y0, cur_y1 = y0, y1
            covered_y += cur_y1 - cur_y0
            area += (x_right - x_left) * covered_y
        return area

    @classmethod
    def analyze_page(cls, page, page_number: int) -> Tuple[PageClassification, PageMetrics, str]:
        """
        Inspects a PyMuPDF page and returns (classification, metrics, human_reason_es).
        """
        rect = page.rect
        page_area = max(0.0, float(rect.width) * float(rect.height))

        (
            char_count,
            alnum_count,
            word_count,
            printable_ratio,
            invisible_ratio,
            has_glyphless,
            line_bboxes,
        ) = cls._compute_text_signals(page)
        (
            image_count,
            raster_count,
            image_cov,
            max_img_cov,
            max_dim_px,
            has_meaningful_raster,
        ) = cls._compute_image_signals(page)

        try:
            drawing_count = len(page.get_drawings() or [])
        except Exception:  # noqa: BLE001
            drawing_count = 0

        metrics = PageMetrics(
            page_number=page_number,
            page_area=page_area,
            char_count=char_count,
            alnum_count=alnum_count,
            word_count=word_count,
            printable_ratio=printable_ratio,
            invisible_text_ratio=invisible_ratio,
            has_glyphless_font=has_glyphless,
            image_count=image_count,
            substantial_image_count=raster_count,
            image_coverage_ratio=image_cov,
            max_image_coverage=max_img_cov,
            max_image_dim_px=max_dim_px,
            has_meaningful_raster=has_meaningful_raster,
            drawing_count=drawing_count,
            native_line_bboxes=line_bboxes,
        )

        has_usable_text = alnum_count >= 1 and printable_ratio >= MIN_PRINTABLE_RATIO
        has_garbled_text = char_count > 0 and printable_ratio < GARBLED_PRINTABLE_RATIO

        # 1. Pre-existing OCR layer: large scan background (single or tiled) + invisible/GlyphLess text.
        if (
            has_usable_text
            and raster_count > 0
            and image_cov >= SUBSTANTIAL_IMAGE_COVERAGE
            and (invisible_ratio >= INVISIBLE_TEXT_OCR_RATIO or has_glyphless)
            and alnum_count >= MIN_EXISTING_OCR_ALNUM
            and word_count >= MIN_EXISTING_OCR_WORDS
        ):
            return (
                PageClassification.EXISTING_OCR,
                metrics,
                "La página ya contiene una capa de texto OCR aprovechable sobre una imagen escaneada.",
            )

        # 2. Pages with extractable native text
        if has_usable_text:
            # 2a. Full-page raster background (e.g. filled scanned form / full-page image template):
            #     fail-closed -> treat as MIXED so OCR inspects raster content & visual redaction is blocked.
            is_full_raster_background = (
                raster_count > 0
                and (image_cov >= FULL_BACKGROUND_COVERAGE or max_img_cov >= FULL_BACKGROUND_SINGLE_COVERAGE)
                and max_dim_px >= MIN_BACKGROUND_DIM_PX
                and invisible_ratio < INVISIBLE_TEXT_OCR_RATIO
            )
            if is_full_raster_background:
                return (
                    PageClassification.MIXED,
                    metrics,
                    "La página combina texto digital con una imagen rasterizada de fondo completo; requiere OCR y revisión.",
                )

            # 2b. Full/dominant scan background with minimal digital stamp/header/footer
            is_scan_with_stamp = (
                raster_count > 0
                and image_cov >= FULL_SCAN_MIXED_COVERAGE
                and alnum_count <= MIXED_MAX_NATIVE_ALNUM
                and word_count <= MIXED_MAX_NATIVE_WORDS
                and invisible_ratio < INVISIBLE_TEXT_OCR_RATIO
            )
            if is_scan_with_stamp:
                return (
                    PageClassification.MIXED,
                    metrics,
                    "La página combina un escaneo de página completa con texto digital mínimo (encabezado/pie); requiere OCR.",
                )

            return (
                PageClassification.DIGITAL,
                metrics,
                "La página contiene texto digital extraíble; no requiere OCR.",
            )

        # 3. No usable text (or garbled font encoding) + ANY meaningful raster image (including tiled strips or cropped scans) -> SCANNED.
        if has_meaningful_raster and (alnum_count == 0 or has_garbled_text or printable_ratio < MIN_PRINTABLE_RATIO):
            reason = (
                "La página contiene texto codificado ilegible sobre imagen escaneada; requiere OCR."
                if has_garbled_text
                else "La página contiene contenido visual rasterizado sin capa de texto recuperable; requiere OCR."
            )
            return PageClassification.SCANNED, metrics, reason

        # 4. No usable text and no meaningful raster image -> EMPTY.
        return (
            PageClassification.EMPTY,
            metrics,
            "La página no contiene texto ni imágenes escaneadas relevantes (página vacía).",
        )

    @staticmethod
    def analyze_rendered_blankness(
        gray_samples: bytes,
        width: int,
        height: int,
        sample_stride: int = 4,
    ) -> Tuple[bool, float]:
        """
        Conservative check on grayscale pixmap bytes (0=black..255=white) to detect ONLY
        genuinely uniform blank sheets without ever misclassifying sparse printed scans as empty.

        Returns (is_blank, ink_ratio).
        """
        total = width * height
        if total <= 0 or not gray_samples:
            return True, 0.0

        mv = memoryview(gray_samples)
        step = max(1, int(sample_stride))
        sampled = mv[::step]
        n = len(sampled)
        if n == 0:
            return True, 0.0

        min_px = 255
        max_px = 0
        dark_count = 0
        for px in sampled:
            if px < min_px:
                min_px = px
            if px > max_px:
                max_px = px
            if px < 230:
                dark_count += 1

        ink_ratio = dark_count / float(n)
        contrast_range = max_px - min_px
        # Only treat as blank if effectively zero dark pixels AND near-zero contrast across the sheet.
        is_blank = ink_ratio < 0.0001 and contrast_range < 25
        return is_blank, ink_ratio
