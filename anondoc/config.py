"""
Centralized Configuration for AnonDoc.
Independent configuration using environment variables or safe defaults.
"""
import os
from pathlib import Path
from typing import List, Set


def _env_int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def _env_int_clamped(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        return default
    return max(lo, min(hi, val))


def _env_float_clamped(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
    except ValueError:
        return default
    if val != val:  # NaN guard
        return default
    return max(lo, min(hi, val))


def _env_list(name: str) -> List[str]:
    return [v.strip() for v in os.getenv(name, "").split(",") if v.strip()]


class AppConfig:
    APP_NAME: str = "AnonDoc"
    VERSION: str = "2.0.0"
    DEBUG: bool = os.getenv("ANONDOC_DEBUG", "False").lower() in ("true", "1", "yes")

    # Storage & Lifecycle
    BASE_TEMP_DIR: Path = Path(os.getenv("ANONDOC_TEMP_DIR", "/tmp/anondoc")).resolve()  # nosec
    JOB_TTL_SECONDS: int = _env_int("ANONDOC_JOB_TTL", 1800)  # 30 minutos

    # Upload limits
    MAX_FILE_SIZE_BYTES: int = _env_int("ANONDOC_MAX_FILE_SIZE", 25 * 1024 * 1024)  # 25 MB
    MAX_PAGES_LIMIT: int = _env_int("ANONDOC_MAX_PAGES", 150)
    MAX_PDF_OBJECTS: int = _env_int("ANONDOC_MAX_PDF_OBJECTS", 200_000)
    # Differentiated PDF raster image pixel limits (anti-decompression-bomb without blocking legitimate scans)
    MAX_IMAGE_DIMENSION: int = _env_int("ANONDOC_MAX_IMAGE_DIMENSION", 32_768)
    MAX_IMAGE_PIXELS_PER_IMAGE: int = _env_int("ANONDOC_MAX_IMAGE_PIXELS_PER_IMAGE", 40_000_000)
    MAX_IMAGE_PIXELS_PER_PAGE: int = _env_int("ANONDOC_MAX_IMAGE_PIXELS_PER_PAGE", 50_000_000)
    MAX_IMAGE_PIXELS: int = _env_int("ANONDOC_MAX_IMAGE_PIXELS", 2_500_000_000)

    # DOCX / ZIP limits
    MAX_DECOMPRESSED_RATIO: float = float(os.getenv("ANONDOC_MAX_ZIP_RATIO", "60"))
    MAX_DOCX_UNCOMPRESSED_BYTES: int = _env_int("ANONDOC_MAX_DOCX_UNCOMPRESSED", 100 * 1024 * 1024)
    MAX_ZIP_ENTRIES: int = _env_int("ANONDOC_MAX_ZIP_ENTRIES", 2000)
    MAX_ZIP_ENTRY_BYTES: int = _env_int("ANONDOC_MAX_ZIP_ENTRY_BYTES", 50 * 1024 * 1024)
    MAX_XML_NODES: int = _env_int("ANONDOC_MAX_XML_NODES", 2_000_000)

    # Processing / resource control
    MAX_CONCURRENT_JOBS: int = _env_int("ANONDOC_MAX_CONCURRENT_JOBS", 2)
    MAX_ACTIVE_JOBS: int = _env_int("ANONDOC_MAX_ACTIVE_JOBS", 100)
    WORKER_TIMEOUT_SECONDS: int = _env_int("ANONDOC_WORKER_TIMEOUT", 60)
    WORKER_MEMORY_BYTES: int = _env_int("ANONDOC_WORKER_MEMORY", 1024 * 1024 * 1024)
    WORKER_CPU_SECONDS: int = _env_int("ANONDOC_WORKER_CPU", 60)
    WORKER_MAX_OUTPUT_BYTES: int = _env_int("ANONDOC_WORKER_MAX_OUTPUT", 20 * 1024 * 1024)
    MAX_TEXT_BLOCK_CHARS: int = _env_int("ANONDOC_MAX_TEXT_BLOCK_CHARS", 200_000)
    MAX_ENTITIES_PER_JOB: int = _env_int("ANONDOC_MAX_ENTITIES", 5000)

    # Rate limiting (per client IP, in-memory, sliding window)
    RATE_LIMIT_REQUESTS: int = _env_int("ANONDOC_RATE_LIMIT", 120)
    RATE_LIMIT_WINDOW_SECONDS: int = _env_int("ANONDOC_RATE_WINDOW", 60)
    UPLOAD_RATE_LIMIT: int = _env_int("ANONDOC_UPLOAD_RATE_LIMIT", 10)

    # Optional local semantic layer (GLiNER). Off by default: deterministic detection only.
    ENABLE_GLINER: bool = os.getenv("ANONDOC_ENABLE_GLINER", "False").lower() in ("true", "1", "yes")

    # Optional local contextual disambiguation via Ollama. Off by default.
    ENABLE_OLLAMA: bool = os.getenv("ANONDOC_ENABLE_OLLAMA", "False").lower() in ("true", "1", "yes")
    OLLAMA_BASE_URL: str = (
        os.getenv("ANONDOC_OLLAMA_BASE_URL")
        or os.getenv("OLLAMA_BASE_URL")
        or "http://127.0.0.1:11434"
    ).strip()
    OLLAMA_MODEL: str = (
        os.getenv("ANONDOC_OLLAMA_MODEL")
        or os.getenv("OLLAMA_MODEL")
        or ""
    ).strip()
    OLLAMA_TIMEOUT_SECONDS: float = _env_float_clamped("ANONDOC_OLLAMA_TIMEOUT", 15.0, 0.5, 120.0)
    OLLAMA_DOC_TIMEOUT_SECONDS: float = _env_float_clamped("ANONDOC_OLLAMA_DOC_TIMEOUT", 60.0, 1.0, 300.0)
    OLLAMA_CONNECT_TIMEOUT_SECONDS: float = _env_float_clamped("ANONDOC_OLLAMA_CONNECT_TIMEOUT", 2.0, 0.2, 15.0)
    OLLAMA_MAX_CONCURRENCY: int = _env_int_clamped("ANONDOC_OLLAMA_MAX_CONCURRENCY", 1, 1, 4)
    OLLAMA_MAX_CANDIDATES_PER_DOC: int = _env_int_clamped("ANONDOC_OLLAMA_MAX_CANDIDATES", 25, 1, 100)
    OLLAMA_CONTEXT_WINDOW_CHARS: int = _env_int_clamped("ANONDOC_OLLAMA_CONTEXT_WINDOW", 180, 40, 500)
    OLLAMA_ALLOW_INTERNAL_HOST: bool = os.getenv("ANONDOC_OLLAMA_ALLOW_INTERNAL_HOST", "False").lower() in ("true", "1", "yes")
    # Disambiguation policy action on authorized LOW/MEDIUM NON_PERSONAL verdicts: 'deselect' | 'filter' | 'advisory'
    OLLAMA_DISAMBIGUATION_POLICY: str = os.getenv("ANONDOC_OLLAMA_POLICY", "deselect").strip().lower() or "deselect"

    # Local OCR configuration (Phase 1: local detection on scanned PDFs; no external APIs).
    ENABLE_OCR: bool = os.getenv("ANONDOC_ENABLE_OCR", "True").lower() in ("true", "1", "yes")
    OCR_ENGINE: str = os.getenv("ANONDOC_OCR_ENGINE", "tesseract").strip().lower()
    OCR_LANGUAGE: str = os.getenv("ANONDOC_OCR_LANG", "spa").strip() or "spa"
    OCR_DPI: int = _env_int("ANONDOC_OCR_DPI", 200)
    OCR_MAX_PIXELS_PER_PAGE: int = _env_int("ANONDOC_OCR_MAX_PIXELS", 16_000_000)
    OCR_PAGE_TIMEOUT_SECONDS: int = _env_int("ANONDOC_OCR_PAGE_TIMEOUT", 20)
    OCR_CONFIDENCE_THRESHOLD: float = float(os.getenv("ANONDOC_OCR_CONFIDENCE_THRESHOLD", "0.65"))
    OCR_MIN_READABLE_CONFIDENCE: float = float(os.getenv("ANONDOC_OCR_MIN_READABLE_CONFIDENCE", "0.25"))
    OCR_THREADS: int = _env_int("ANONDOC_OCR_THREADS", 1)
    OCR_BATCH_PAGES: int = _env_int("ANONDOC_OCR_BATCH_PAGES", 10)
    MAX_ANALYSIS_TIMEOUT_SECONDS: int = _env_int("ANONDOC_MAX_ANALYSIS_TIMEOUT", 600)
    OCR_ENABLE_OSD: bool = os.getenv("ANONDOC_OCR_ENABLE_OSD", "True").lower() in ("true", "1", "yes")

    # Phase 2: Irreversible visual redaction on scanned/mixed PDFs
    VISUAL_REDACTION_DPI: int = _env_int("ANONDOC_VISUAL_REDACTION_DPI", 200)
    VISUAL_REDACTION_MARGIN_PTS: float = float(os.getenv("ANONDOC_VISUAL_REDACTION_MARGIN_PTS", "3.0"))
    VISUAL_REDACTION_BATCH_PAGES: int = _env_int("ANONDOC_VISUAL_REDACTION_BATCH_PAGES", 5)
    MAX_ANONYMIZE_TIMEOUT_SECONDS: int = _env_int("ANONDOC_MAX_ANONYMIZE_TIMEOUT", 900)

    @classmethod
    def ocr_settings(cls) -> dict:
        """Serializable OCR & visual-redaction runtime settings passed explicitly to the isolated worker."""
        return {
            "enabled": bool(cls.ENABLE_OCR),
            "engine": cls.OCR_ENGINE,
            "language": cls.OCR_LANGUAGE,
            "dpi": int(cls.OCR_DPI),
            "max_pixels_per_page": int(cls.OCR_MAX_PIXELS_PER_PAGE),
            "page_timeout_seconds": int(cls.OCR_PAGE_TIMEOUT_SECONDS),
            "confidence_threshold": float(cls.OCR_CONFIDENCE_THRESHOLD),
            "min_readable_confidence": float(cls.OCR_MIN_READABLE_CONFIDENCE),
            "threads": int(cls.OCR_THREADS),
            "enable_osd": bool(cls.OCR_ENABLE_OSD),
            "visual_redaction_dpi": int(cls.VISUAL_REDACTION_DPI),
            "visual_redaction_margin_pts": float(cls.VISUAL_REDACTION_MARGIN_PTS),
        }

    # Formats: real type is decided from content, never from client-provided MIME.
    ALLOWED_EXTENSIONS: Set[str] = {".pdf", ".docx"}

    # API & Network
    HOST: str = os.getenv("ANONDOC_HOST", "127.0.0.1")
    PORT: int = _env_int("ANONDOC_PORT", 8000)
    # Same-origin only by default. Example: ANONDOC_CORS_ORIGINS="https://a.example,https://b.example"
    CORS_ORIGINS: List[str] = _env_list("ANONDOC_CORS_ORIGINS")
    ENABLE_DOCS: bool = os.getenv("ANONDOC_ENABLE_DOCS", "False").lower() in ("true", "1", "yes")

    # Redaction defaults
    DEFAULT_REDACTION_PLACEHOLDER: str = "[DATO ANONIMIZADO]"

    @classmethod
    def ensure_directories(cls):
        cls.BASE_TEMP_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
