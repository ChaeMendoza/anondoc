/**
 * AnonDoc - PDF Coordinate Transformation Utilities
 * Maps PyMuPDF `pdf_points` bounding boxes into PDF.js viewport CSS coordinates
 * using ONLY official PDF.js PageViewport APIs:
 *   sourceViewport.convertToPdfPoint(...) + targetViewport.convertToViewportRectangle(...)
 *
 * Verified coordinate-space rules (matching AnonDoc backend without backend changes):
 *  - Native text & existing OCR layers (`PDFEngine._extract_native_regions` via `page.get_text("words")`):
 *    PyMuPDF emits `pdf_points` in UNROTATED CropBox top-left space -> sourceViewport = page.getViewport({ scale: 1, rotation: 0 }).
 *  - Freshly OCR-processed raster pages (`image_bbox_to_pdf_bbox` from `page.get_pixmap()`):
 *    PyMuPDF maps raster pixels onto rotated `page.rect` -> sourceViewport = page.getViewport({ scale: 1, rotation: page.rotate }).
 *
 * Handles intrinsic PDF rotation (0/90/180/270), extra viewer rotation,
 * non-zero CropBox/MediaBox offsets, arbitrary page dimensions, zoom/scale,
 * and DPR/HiDPI separation cleanly.
 */
(function (root) {
  "use strict";

  /**
   * Determines whether an entity's `pdf_points` bounding boxes on `pageNumber`
   * originate from raster OCR (`page.rect` displayed space) vs PyMuPDF text
   * extraction (`page.get_text("words")` unrotated CropBox space).
   *
   * @param {object|null} entity - PIIEntityDTO
   * @param {object|null} ocrSummary - OCRDocumentSummaryDTO
   * @param {number} pageNumber - 1-based PDF page number
   * @returns {"displayed"|"unrotated"}
   */
  function resolveBboxOriginSpace(entity, ocrSummary, pageNumber) {
    if (!entity || entity.content_origin !== "ocr") {
      return "unrotated";
    }
    if (ocrSummary && Array.isArray(ocrSummary.pages)) {
      const pageReport = ocrSummary.pages.find(function (p) {
        return Number(p.page_number) === Number(pageNumber);
      });
      if (pageReport) {
        if (pageReport.ocr_applied) return "displayed";
        if (pageReport.status === "existing_ocr") return "unrotated";
      }
    }
    return "displayed";
  }

  /**
   * Converts a single PyMuPDF `pdf_points` box ({ x0, y0, x1, y1 }) into a
   * viewport rectangle ({ left, top, width, height, pdfRect }) for any target
   * PDF.js viewport (zoom, scale, intrinsic + user rotation).
   *
   * @param {{ x0: number, y0: number, x1: number, y1: number, coord_space?: string }} bbox
   * @param {object} sourceViewport - page.getViewport({ scale: 1, rotation: 0 | page.rotate })
   * @param {object} targetViewport - page.getViewport({ scale, rotation })
   * @returns {{ left: number, top: number, width: number, height: number, pdfRect: number[] } | null}
   */
  function pdfBboxToViewportRect(bbox, sourceViewport, targetViewport) {
    if (!bbox || !sourceViewport || !targetViewport) return null;
    if (bbox.coord_space && bbox.coord_space !== "pdf_points") return null;

    const x0 = Number(bbox.x0);
    const y0 = Number(bbox.y0);
    const x1 = Number(bbox.x1);
    const y1 = Number(bbox.y1);
    if (![x0, y0, x1, y1].every(Number.isFinite)) return null;

    // 1. Map PyMuPDF source coordinates -> raw PDF user-space via PDF.js sourceViewport
    const p1 = sourceViewport.convertToPdfPoint(x0, y0);
    const p2 = sourceViewport.convertToPdfPoint(x1, y1);
    const pdfRect = [p1[0], p1[1], p2[0], p2[1]];

    // 2. Project raw PDF user-space rect -> target PDF.js viewport CSS pixels
    const vpRect = targetViewport.convertToViewportRectangle(pdfRect);
    const left = Math.min(vpRect[0], vpRect[2]);
    const top = Math.min(vpRect[1], vpRect[3]);
    const right = Math.max(vpRect[0], vpRect[2]);
    const bottom = Math.max(vpRect[1], vpRect[3]);

    return {
      left: left,
      top: top,
      width: Math.max(0, right - left),
      height: Math.max(0, bottom - top),
      pdfRect: pdfRect,
    };
  }

  /**
   * Computes HiDPI-aware canvas backing dimensions and CSS dimensions for a
   * PDF.js viewport, clamping pixel area safely for large documents.
   *
   * @param {object} viewport - PDF.js PageViewport
   * @param {number} devicePixelRatio - window.devicePixelRatio (default 1)
   * @param {number} [maxCanvasPixels=16777216] - safety cap (16 Mpx)
   */
  function computeCanvasMetrics(viewport, devicePixelRatio, maxCanvasPixels) {
    const rawDpr = Number(devicePixelRatio);
    const dpr = Number.isFinite(rawDpr) && rawDpr > 0 ? Math.min(rawDpr, 3) : 1;
    const cap = Number.isFinite(maxCanvasPixels) && maxCanvasPixels > 0 ? maxCanvasPixels : 16 * 1024 * 1024;

    const cssWidth = viewport.width;
    const cssHeight = viewport.height;
    let effectiveScale = dpr;
    const desiredPixels = cssWidth * effectiveScale * cssHeight * effectiveScale;
    if (desiredPixels > cap && desiredPixels > 0) {
      effectiveScale = effectiveScale * Math.sqrt(cap / desiredPixels);
    }

    return {
      cssWidth: cssWidth,
      cssHeight: cssHeight,
      pixelWidth: Math.max(1, Math.floor(cssWidth * effectiveScale)),
      pixelHeight: Math.max(1, Math.floor(cssHeight * effectiveScale)),
      outputScale: effectiveScale,
      transform: effectiveScale !== 1 ? [effectiveScale, 0, 0, effectiveScale, 0, 0] : null,
    };
  }

  /**
   * Computes fit-to-width scale for a page given container inner width (px).
   */
  function computeFitWidthScale(displayViewportAt1, containerWidth, extraRotation, minScale, maxScale) {
    if (!displayViewportAt1 || !Number.isFinite(containerWidth) || containerWidth <= 0) return 1;
    const rot = ((Number(extraRotation) || 0) % 360 + 360) % 360;
    const swap = rot === 90 || rot === 270;
    const pageWidthPts = swap ? displayViewportAt1.height : displayViewportAt1.width;
    if (!pageWidthPts || pageWidthPts <= 0) return 1;
    const lo = typeof minScale === "number" ? minScale : 0.4;
    const hi = typeof maxScale === "number" ? maxScale : 3.0;
    return Math.max(lo, Math.min(hi, containerWidth / pageWidthPts));
  }

  const api = {
    resolveBboxOriginSpace: resolveBboxOriginSpace,
    pdfBboxToViewportRect: pdfBboxToViewportRect,
    computeCanvasMetrics: computeCanvasMetrics,
    computeFitWidthScale: computeFitWidthScale,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  root.AnonDocPdfCoords = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
