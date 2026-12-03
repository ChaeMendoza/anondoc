"""
Multi-signal PDF page classifier for intelligent per-page OCR routing.

Avoids naive text-length checks so short digital pages (titles, annexes)
are not confused with scanned pages, pre-existing OCR layers are recognized
and reused, and empty pages skip OCR completely.
"""
import re
from dataclasses import dataclass, field
from typing import List, Tuple

from anondoc.domain.entities import BoundingBox, PageClassification

_WORD_RE = re.compile(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9]{2,}")

# Justified structural thresholds (document-independent ratios & pixel floors):
# - MIN_SCAN_IMAGE_COVERAGE: raster image area relative to page area required to treat a
#   textless page as a scan (5% excludes tiny 16x16 icons/spacers while keeping cropped slips/IDs).
# - SUBSTANTIAL_IMAGE_COVERAGE: raster coverage suggesting a full/half-page scanned background (55%).
# - FULL_SCAN_MIXED_COVERAGE: dominant raster background when small digital headers/footers exist (65%).
# - INVISIBLE_TEXT_OCR_RATIO: fraction of characters drawn with PDF render mode 3 (invisible text),
#   characteristic of pre-existing OCR layers produced by OCRmyPDF/Acrobat/Tesseract/ABBYY.
# - MIN_PRINTABLE_RATIO: minimum ratio of valid printable characters to detect broken ToUnicode CMaps.
# - MIN_IMAGE_DIM_PX: minimum raster pixel dimensions to consider an image text-bearing.
MIN_SCAN_IMAGE_COVERAGE = 0.05
SUBSTANTIAL_IMAGE_COVERAGE = 0.55
FULL_SCAN_MIXED_COVERAGE = 0.65
INVISIBLE_TEXT_OCR_RATIO = 0.70
MIN_PRINTABLE_RATIO = 0.75
GARBLED_PRINTABLE_RATIO = 0.50
MIN_IMAGE_WIDTH_PX = 100
MIN_IMAGE_HEIGHT_PX = 40
# Thresholds for distinguishing a digital page with an embedded figure vs a full-page scan with a stamped header/footer.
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
    drawing_count: int = 0
    native_line_bboxes: List[BoundingBox] = field(default_factory=list)


class PageAnalyzer:
    """Classifies individual PDF pages using text, font/render-mode, and raster-image signals."""

    @staticmethod
    def _compute_text_signals(page) -> Tuple[int, int, int, float, float, bool, List[BoundingBox]]:
        raw_text = page.get_text("text") or ""
        non_ws = [c for c in raw_text if not c.isspace()]
        char_count = len(non_ws)
        alnum_count = sum(1 for c in non_ws if c.isalnum())
        word_count = len(_WORD_RE.findall(raw_text))

        if char_count > 0:
            bad = sum(1 for c in non_ws if c == "\ufffd" or (ord(c) < 32 and c not in "\t\n\r"))
            printable_ratio = (char_count - bad) / float(char_count)
        else:
            printable_ratio = 1.0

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
            text_dict = page.get_text("dict") or {}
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
    def _compute_image_signals(page) -> Tuple[int, int, float, float]:
        rect = page.rect
        page_area = max(1.0, float(rect.width) * float(rect.height))

        image_count = 0
        substantial_count = 0
        max_cov = 0.0
        covered_rects: List[Tuple[float, float, float, float]] = []

        try:
            img_infos = page.get_image_info(xrefs=True) or []
        except Exception:  # noqa: BLE001
            img_infos = []

        for info in img_infos:
            image_count += 1
            bbox = info.get("bbox")
            w_px = int(info.get("width", 0) or 0)
            h_px = int(info.get("height", 0) or 0)
            if not bbox or len(bbox) != 4:
                continue
            x0 = max(rect.x0, float(bbox[0]))
            y0 = max(rect.y0, float(bbox[1]))
            x1 = min(rect.x1, float(bbox[2]))
            y1 = min(rect.y1, float(bbox[3]))
            if x1 <= x0 or y1 <= y0:
                continue
            area = (x1 - x0) * (y1 - y0)
            cov = min(1.0, area / page_area)
            if w_px >= MIN_IMAGE_WIDTH_PX and h_px >= MIN_IMAGE_HEIGHT_PX and cov >= MIN_SCAN_IMAGE_COVERAGE:
                substantial_count += 1
                covered_rects.append((x0, y0, x1, y1))
                if cov > max_cov:
                    max_cov = cov

        # Fallback if page has images without bbox placement metadata
        if image_count == 0:
            raw_imgs = page.get_images(full=False) or []
            for img in raw_imgs:
                image_count += 1
                w_px = int(img[2]) if len(img) > 2 else 0
                h_px = int(img[3]) if len(img) > 3 else 0
                if w_px >= MIN_IMAGE_WIDTH_PX and h_px >= MIN_IMAGE_HEIGHT_PX:
                    substantial_count += 1
                    max_cov = max(max_cov, 0.50)

        # Approximate union coverage without external geometry deps via sweep-line x-intervals.
        total_cov = PageAnalyzer._union_area(covered_rects) / page_area if covered_rects else max_cov
        return image_count, substantial_count, min(1.0, total_cov), min(1.0, max_cov)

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
        image_count, substantial_imgs, image_cov, max_img_cov = cls._compute_image_signals(page)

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
            substantial_image_count=substantial_imgs,
            image_coverage_ratio=image_cov,
            max_image_coverage=max_img_cov,
            drawing_count=drawing_count,
            native_line_bboxes=line_bboxes,
        )

        has_usable_text = alnum_count >= 1 and printable_ratio >= MIN_PRINTABLE_RATIO
        has_garbled_text = char_count > 0 and printable_ratio < GARBLED_PRINTABLE_RATIO

        # 1. Pre-existing OCR layer: large background scan image + invisible (render mode 3) or GlyphLess text.
        if (
            has_usable_text
            and substantial_imgs > 0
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

        # 2. Pure digital page or digital page with figures:
        #    Even a very short digital page (e.g. 'Anexo 1') has no full-page scan background -> DIGITAL.
        if has_usable_text:
            # Check for a full-page scan that only carries a minimal digital stamp/header/footer.
            is_scan_with_stamp = (
                substantial_imgs > 0
                and max_img_cov >= FULL_SCAN_MIXED_COVERAGE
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

        # 3. No usable text (or garbled font encoding) + substantial raster image -> SCANNED.
        if substantial_imgs > 0 and (alnum_count == 0 or has_garbled_text or printable_ratio < MIN_PRINTABLE_RATIO):
            reason = (
                "La página contiene texto codificado ilegible sobre imagen escaneada; requiere OCR."
                if has_garbled_text
                else "La página contiene imagen escaneada sin capa de texto recuperable; requiere OCR."
            )
            return PageClassification.SCANNED, metrics, reason

        # 4. No usable text and no substantial raster image -> EMPTY.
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
        sample_stride: int = 8,
    ) -> Tuple[bool, float]:
        """
        Fast check on grayscale pixmap bytes (1 byte per pixel, 0=black..255=white)
        to distinguish an empty/blank white scan from a page containing ink/noise.

        Returns (is_blank, ink_ratio) where ink_ratio is the fraction of sampled pixels
        significantly darker than the page background.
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

        # Estimate background brightness from sampled max/bright pixels; count pixels darker than 230.
        dark_count = sum(1 for px in sampled if px < 230)
        ink_ratio = dark_count / float(n)
        # Fewer than 0.05% dark pixels indicates an effectively blank sheet.
        return ink_ratio < 0.0005, ink_ratio
