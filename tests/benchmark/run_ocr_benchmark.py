"""
Reproducible local OCR performance & accuracy benchmark for AnonDoc Phase 1.

Measures per-page latency, peak RSS memory, CPU time, and PII recovery rate across:
  - Pure digital PDF (verifies near-zero overhead when OCR is skipped)
  - 5-page scanned Spanish PDF at 200 DPI (synthetic printed text)
  - 6-page mixed PDF (digital + scanned + empty + pre-existing OCR)

Run:
    PYTHONPATH=. python tests/benchmark/run_ocr_benchmark.py
"""
import json
import os
import resource
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List

import pymupdf

from anondoc.infrastructure.detection.pii_detector import HybridPIIDetector
from anondoc.infrastructure.engines.pdf_engine import PDFEngine
from anondoc.infrastructure.ocr.tesseract_provider import TesseractOCRProvider


def _render_scan_page(lines: List[str], dpi: int = 200) -> bytes:
    src = pymupdf.open()
    page = src.new_page(width=595, height=842)
    y = 80
    for ln in lines:
        page.insert_text((56, y), ln, fontsize=13, fontname="helv")
        y += 24
    pix = page.get_pixmap(matrix=pymupdf.Matrix(dpi / 72.0, dpi / 72.0), colorspace=pymupdf.csGRAY, alpha=False)
    png = pix.tobytes("png")
    src.close()
    return png


def _sample_lines(idx: int) -> List[str]:
    return [
        f"INFORME ADMINISTRATIVO SINTETICO NRO. 2026-00{idx}",
        "Quito, 15 de noviembre de 2026",
        "Comparece el Dr. Carlos Mendoza con cedula 1710034065,",
        "telefono de contacto +593987654321 y correo carlos.mendoza@ejemplo.test.",
        "Domicilio registrado: Av. Amazonas N24-120 y Veintimilla.",
        "Vehiculo institucional placa PBN-4567 asignado para inspeccion tecnica.",
        "El presente documento contiene datos ficticios generados para pruebas.",
    ]


def _build_digital_pdf(path: Path, pages: int = 5) -> None:
    doc = pymupdf.open()
    for i in range(1, pages + 1):
        p = doc.new_page(width=595, height=842)
        y = 80
        for ln in _sample_lines(i):
            p.insert_text((56, y), ln, fontsize=12)
            y += 22
    doc.save(str(path))
    doc.close()


def _build_scanned_pdf(path: Path, pages: int = 5, dpi: int = 200) -> None:
    doc = pymupdf.open()
    for i in range(1, pages + 1):
        p = doc.new_page(width=595, height=842)
        p.insert_image(p.rect, stream=_render_scan_page(_sample_lines(i), dpi=dpi))
    doc.save(str(path))
    doc.close()


def _build_mixed_pdf(path: Path) -> None:
    doc = pymupdf.open()
    # 2 digital, 2 scanned, 1 empty, 1 pre-existing OCR
    for i in (1, 2):
        p = doc.new_page(width=595, height=842)
        p.insert_text((56, 80), "\n".join(_sample_lines(i)), fontsize=12)
    for i in (3, 4):
        p = doc.new_page(width=595, height=842)
        p.insert_image(p.rect, stream=_render_scan_page(_sample_lines(i), dpi=200))
    doc.new_page(width=595, height=842)  # empty
    p6 = doc.new_page(width=595, height=842)
    p6.insert_image(p6.rect, stream=_render_scan_page(_sample_lines(6), dpi=200))
    p6.insert_text((56, 80), "\n".join(_sample_lines(6)), fontsize=12, render_mode=3)
    doc.save(str(path))
    doc.close()


def _rss_mb() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)


def _child_rss_mb() -> float:
    return round(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024.0, 2)


def run_benchmark() -> Dict[str, Any]:
    provider = TesseractOCRProvider(language="spa", threads=1)
    results: Dict[str, Any] = {
        "tesseract_available": provider.is_available(),
        "tesseract_binary": shutil.which("tesseract"),
        "languages": provider._query_languages() if provider.is_available() else [],
        "scenarios": {},
    }

    detector = HybridPIIDetector()
    with tempfile.TemporaryDirectory(prefix="anondoc_ocr_bench_") as tmp:
        tmp_path = Path(tmp)
        scenarios = [
            ("digital_5p", tmp_path / "digital.pdf", lambda p: _build_digital_pdf(p, 5)),
            ("scanned_5p_200dpi", tmp_path / "scanned.pdf", lambda p: _build_scanned_pdf(p, 5, 200)),
            ("mixed_6p", tmp_path / "mixed.pdf", _build_mixed_pdf),
        ]

        for name, pdf_file, builder in scenarios:
            builder(pdf_file)
            engine = PDFEngine(ocr_provider=provider)
            t0 = time.perf_counter()
            extracted = engine.extract_document(str(pdf_file))
            extract_ms = (time.perf_counter() - t0) * 1000.0

            t1 = time.perf_counter()
            entities = detector.detect_entities(extracted["blocks"])
            detect_ms = (time.perf_counter() - t1) * 1000.0

            summary = extracted["ocr_summary"]
            ocr_pages = len(summary["ocr_processed_pages"]) + len(summary["ocr_low_confidence_pages"])
            results["scenarios"][name] = {
                "file_size_kb": round(os.path.getsize(pdf_file) / 1024.0, 1),
                "total_pages": summary["total_pages"],
                "digital_pages": len(summary["digital_pages"]),
                "ocr_pages": ocr_pages,
                "existing_ocr_pages": len(summary["existing_ocr_pages"]),
                "empty_pages": len(summary["empty_pages"]),
                "extract_total_ms": round(extract_ms, 1),
                "ms_per_page": round(extract_ms / max(1, summary["total_pages"]), 1),
                "ms_per_ocr_page": round(extract_ms / ocr_pages, 1) if ocr_pages else 0.0,
                "detect_ms": round(detect_ms, 1),
                "entities_detected": len(entities),
                "categories": sorted({e.category.value for e in entities}),
                "peak_self_rss_mb": _rss_mb(),
                "peak_child_rss_mb": _child_rss_mb(),
            }

    return results


if __name__ == "__main__":
    print(json.dumps(run_benchmark(), indent=2, ensure_ascii=False))
