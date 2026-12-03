"""
Optional PaddleOCR Provider Adapter (extensibility implementation).

NOT required in production requirements.txt because PaddlePaddle exceeds
AnonDoc's isolated worker RLIMIT_AS (1 GB) and RLIMIT_NOFILE (64) defaults.
Provides a drop-in IOCRProvider adapter with lazy import and model reuse
if a future deployment chooses PaddleOCR with elevated worker quotas.
"""
import importlib.util
import io
import logging
import time
from typing import Any, Callable, List, Optional

from anondoc.domain.entities import BoundingBox, ContentOrigin, ExtractedRegion, OCRResult
from anondoc.domain.interfaces import IOCRProvider

ops_log = logging.getLogger("anondoc.ops")

_LANG_MAP = {
    "spa": "es",
    "es": "es",
    "eng": "en",
    "en": "en",
    "spa+eng": "es",
}


class PaddleOCRProvider(IOCRProvider):
    """Optional local PaddleOCR adapter with lazy loading and singleton model caching."""

    def __init__(
        self,
        language: str = "spa",
        confidence_threshold: float = 0.65,
        use_angle_cls: bool = True,
    ):
        self.language = _LANG_MAP.get((language or "spa").lower(), "es")
        self.confidence_threshold = float(confidence_threshold)
        self.use_angle_cls = bool(use_angle_cls)
        self._engine: Optional[Any] = None

    @property
    def name(self) -> str:
        return "paddleocr"

    def is_available(self) -> bool:
        if self._engine is not None:
            return True
        return importlib.util.find_spec("paddleocr") is not None

    def _get_engine(self) -> Optional[Any]:
        if self._engine is not None:
            return self._engine
        if not self.is_available():
            return None
        try:
            from paddleocr import PaddleOCR  # type: ignore[import-not-found]
            self._engine = PaddleOCR(
                use_angle_cls=self.use_angle_cls,
                lang=self.language,
                use_gpu=False,
                show_log=False,
            )
        except Exception:  # noqa: BLE001
            self._engine = None
        return self._engine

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
        started = time.monotonic()
        engine = self._get_engine()
        if engine is None:
            return OCRResult(
                page_number=page_number,
                engine=self.name,
                language=self.language,
                render_dpi=render_dpi,
                image_width=image_width,
                image_height=image_height,
                page_width_pts=page_width_pts,
                page_height_pts=page_height_pts,
                processing_time_ms=(time.monotonic() - started) * 1000.0,
                error="ocr_provider_unavailable",
            )

        try:
            import numpy as np
            from PIL import Image  # type: ignore[import-not-found]

            with Image.open(io.BytesIO(image_bytes)) as img:
                img_array = np.array(img.convert("RGB"))
            raw_output = engine.ocr(img_array, cls=self.use_angle_cls)
        except Exception:  # noqa: BLE001
            ops_log.warning("op=ocr_page engine=paddleocr page=%d result=error", page_number)
            return OCRResult(
                page_number=page_number,
                engine=self.name,
                language=self.language,
                render_dpi=render_dpi,
                image_width=image_width,
                image_height=image_height,
                page_width_pts=page_width_pts,
                page_height_pts=page_height_pts,
                processing_time_ms=(time.monotonic() - started) * 1000.0,
                error="ocr_engine_failed",
            )

        elapsed_ms = (time.monotonic() - started) * 1000.0
        text_parts: List[str] = []
        regions: List[ExtractedRegion] = []
        confs: List[float] = []
        cursor = 0

        lines = (raw_output[0] if raw_output and isinstance(raw_output, list) else []) or []
        for line_idx, entry in enumerate(lines):
            if not entry or len(entry) < 2:
                continue
            polygon, rec = entry[0], entry[1]
            line_text = str(rec[0]).strip() if rec else ""
            if not line_text:
                continue
            conf = max(0.0, min(1.0, float(rec[1]))) if rec and len(rec) > 1 else None
            xs = [float(pt[0]) for pt in polygon]
            ys = [float(pt[1]) for pt in polygon]
            x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)

            if text_parts:
                text_parts.append("\n")
                cursor += 1
            start = cursor
            text_parts.append(line_text)
            cursor += len(line_text)
            end = cursor

            img_bbox = BoundingBox(x0=x0, y0=y0, x1=x1, y1=y1, coord_space="image_pixels")
            pdf_bbox = coord_transformer(x0, y0, x1, y1) if coord_transformer is not None else None
            if conf is not None:
                confs.append(conf)

            regions.append(
                ExtractedRegion(
                    text=line_text,
                    page_number=page_number,
                    origin=ContentOrigin.OCR,
                    pdf_bbox=pdf_bbox,
                    image_bbox=img_bbox,
                    confidence=conf,
                    char_start=start,
                    char_end=end,
                    line_index=line_idx,
                )
            )

        avg_conf = (sum(confs) / len(confs)) if confs else None
        low_conf = avg_conf is not None and avg_conf < self.confidence_threshold
        return OCRResult(
            page_number=page_number,
            text="".join(text_parts),
            regions=regions,
            average_confidence=avg_conf,
            origin=ContentOrigin.OCR,
            engine=self.name,
            language=self.language,
            render_dpi=render_dpi,
            image_width=image_width,
            image_height=image_height,
            page_width_pts=page_width_pts,
            page_height_pts=page_height_pts,
            processing_time_ms=elapsed_ms,
            error=None,
            low_confidence=low_conf,
        )
