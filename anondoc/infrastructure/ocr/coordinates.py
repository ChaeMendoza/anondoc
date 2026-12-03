"""
Coordinate transformation and spatial geometry helpers for OCR.

Strictly separates rendered raster coordinates ('image_pixels') from
PyMuPDF page display coordinates ('pdf_points', 1/72 inch).
"""
import math
from typing import Optional

from anondoc.domain.entities import BoundingBox


def compute_safe_render_dpi(
    page_width_pts: float,
    page_height_pts: float,
    target_dpi: int = 200,
    max_pixels: int = 16_000_000,
    min_dpi: int = 72,
) -> int:
    """
    Computes a bounded render DPI so oversized pages (e.g. architectural sheets)
    never allocate excessive raster buffers inside the memory-limited worker.
    """
    safe_target = max(min_dpi, int(target_dpi))
    if page_width_pts <= 0 or page_height_pts <= 0 or max_pixels <= 0:
        return safe_target

    est_w = (page_width_pts / 72.0) * safe_target
    est_h = (page_height_pts / 72.0) * safe_target
    est_pixels = est_w * est_h
    if est_pixels <= max_pixels:
        return safe_target

    scale = math.sqrt(max_pixels / est_pixels)
    return max(min_dpi, int(math.floor(safe_target * scale)))


def image_bbox_to_pdf_bbox(
    x0_px: float,
    y0_px: float,
    x1_px: float,
    y1_px: float,
    image_width: int,
    image_height: int,
    page_rect_x0: float,
    page_rect_y0: float,
    page_rect_width: float,
    page_rect_height: float,
) -> BoundingBox:
    """
    Transforms a bounding box from rendered pixmap space ('image_pixels')
    into PyMuPDF page display coordinates ('pdf_points').

    PyMuPDF's page.get_pixmap() maps page.rect (which already reflects page
    rotation and cropbox) linearly onto [0..image_width] x [0..image_height].
    """
    if image_width <= 0 or image_height <= 0 or page_rect_width <= 0 or page_rect_height <= 0:
        raise ValueError("Invalid image or page dimensions for coordinate transformation.")

    sx = page_rect_width / float(image_width)
    sy = page_rect_height / float(image_height)

    px0 = min(x0_px, x1_px)
    py0 = min(y0_px, y1_px)
    px1 = max(x0_px, x1_px)
    py1 = max(y0_px, y1_px)

    pdf_x0 = page_rect_x0 + px0 * sx
    pdf_y0 = page_rect_y0 + py0 * sy
    pdf_x1 = page_rect_x0 + px1 * sx
    pdf_y1 = page_rect_y0 + py1 * sy

    max_x = page_rect_x0 + page_rect_width
    max_y = page_rect_y0 + page_rect_height

    pdf_x0 = max(page_rect_x0, min(max_x, pdf_x0))
    pdf_y0 = max(page_rect_y0, min(max_y, pdf_y0))
    pdf_x1 = max(page_rect_x0, min(max_x, pdf_x1))
    pdf_y1 = max(page_rect_y0, min(max_y, pdf_y1))

    return BoundingBox(
        x0=pdf_x0,
        y0=pdf_y0,
        x1=pdf_x1,
        y1=pdf_y1,
        coord_space="pdf_points",
    )


def bbox_overlap_ratio(a: Optional[BoundingBox], b: Optional[BoundingBox]) -> float:
    """
    Returns intersection_area / min(area_a, area_b) in [0.0, 1.0].
    Refuses to compare bounding boxes in different coordinate spaces.
    """
    if a is None or b is None:
        return 0.0
    if a.coord_space != b.coord_space:
        raise ValueError(
            f"Cannot compare bounding boxes in different spaces: {a.coord_space} vs {b.coord_space}"
        )

    ix0 = max(a.x0, b.x0)
    iy0 = max(a.y0, b.y0)
    ix1 = min(a.x1, b.x1)
    iy1 = min(a.y1, b.y1)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0

    inter = (ix1 - ix0) * (iy1 - iy0)
    area_a = max(0.0, (a.x1 - a.x0) * (a.y1 - a.y0))
    area_b = max(0.0, (b.x1 - b.x0) * (b.y1 - b.y0))
    denom = min(area_a, area_b)
    if denom <= 0.0:
        return 0.0
    return min(1.0, inter / denom)
