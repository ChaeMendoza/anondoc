"""
Factory for local OCR providers with per-configuration reuse so engines
and models are not repeatedly initialized across pages or calls.
"""
import threading
from typing import Dict, Optional, Tuple

from anondoc.config import AppConfig
from anondoc.domain.interfaces import IOCRProvider
from anondoc.infrastructure.ocr.paddle_provider import PaddleOCRProvider
from anondoc.infrastructure.ocr.tesseract_provider import TesseractOCRProvider

_CACHE_LOCK = threading.Lock()
_PROVIDER_CACHE: Dict[Tuple[str, str, int, float, float], IOCRProvider] = {}


def build_ocr_provider(
    engine: Optional[str] = None,
    language: Optional[str] = None,
    threads: Optional[int] = None,
    timeout_seconds: Optional[float] = None,
    confidence_threshold: Optional[float] = None,
) -> IOCRProvider:
    """Returns a cached local IOCRProvider matching the requested configuration."""
    eng = (engine or AppConfig.OCR_ENGINE or "tesseract").strip().lower()
    lang = (language or AppConfig.OCR_LANGUAGE or "spa").strip()
    n_threads = int(threads if threads is not None else AppConfig.OCR_THREADS)
    timeout = float(timeout_seconds if timeout_seconds is not None else AppConfig.OCR_PAGE_TIMEOUT_SECONDS)
    conf_thr = float(
        confidence_threshold if confidence_threshold is not None else AppConfig.OCR_CONFIDENCE_THRESHOLD
    )

    key = (eng, lang, n_threads, timeout, conf_thr)
    with _CACHE_LOCK:
        cached = _PROVIDER_CACHE.get(key)
        if cached is not None:
            return cached

        if eng == "paddleocr":
            provider: IOCRProvider = PaddleOCRProvider(
                language=lang,
                confidence_threshold=conf_thr,
            )
        else:
            provider = TesseractOCRProvider(
                language=lang,
                threads=n_threads,
                default_timeout_seconds=timeout,
                confidence_threshold=conf_thr,
            )

        _PROVIDER_CACHE[key] = provider
        return provider


def clear_provider_cache() -> None:
    """Clears cached OCR provider instances (useful in tests)."""
    with _CACHE_LOCK:
        _PROVIDER_CACHE.clear()
