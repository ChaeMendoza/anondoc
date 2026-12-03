"""
Local OCR subsystem for AnonDoc (Phase 1).

Provides independent, local-only optical character recognition, multi-signal
PDF page classification, and strict image-to-PDF coordinate transformations.
"""
from anondoc.infrastructure.ocr.coordinates import (
    bbox_overlap_ratio,
    compute_safe_render_dpi,
    image_bbox_to_pdf_bbox,
)
from anondoc.infrastructure.ocr.factory import build_ocr_provider
from anondoc.infrastructure.ocr.page_analyzer import PageAnalyzer, PageMetrics
from anondoc.infrastructure.ocr.paddle_provider import PaddleOCRProvider
from anondoc.infrastructure.ocr.tesseract_provider import TesseractOCRProvider

__all__ = [
    "PageAnalyzer",
    "PageMetrics",
    "PaddleOCRProvider",
    "TesseractOCRProvider",
    "bbox_overlap_ratio",
    "build_ocr_provider",
    "compute_safe_render_dpi",
    "image_bbox_to_pdf_bbox",
]
