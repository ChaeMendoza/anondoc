"""
Centralized Configuration for AnonDoc.
Single source of truth reading environment variables with strict validation and safe defaults.
"""
import logging
import math
import os
from pathlib import Path
from typing import List, Mapping, Optional, Sequence, Set

config_log = logging.getLogger("anondoc.config")

_TRUE_VALUES = frozenset({"true", "1", "yes", "on"})
_FALSE_VALUES = frozenset({"false", "0", "no", "off"})

VALID_OLLAMA_POLICIES = ("advisory", "deselect", "filter")
VALID_OCR_ENGINES = ("tesseract", "paddleocr")

DEFAULT_GLINER_MODEL = "urchade/gliner_multi-v2.1"
DEFAULT_GLINER_MODEL_REVISION = "443d26d654e0324125a96bebd8e796c14ff2efe6"


def _get_env(name: str, environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    source = os.environ if environ is None else environ
    return source.get(name)


def _env_bool(
    name: str,
    default: bool,
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> bool:
    raw = _get_env(name, environ)
    if raw is None or not raw.strip():
        return default
    norm = raw.strip().lower()
    if norm in _TRUE_VALUES:
        return True
    if norm in _FALSE_VALUES:
        return False
    config_log.warning("event=invalid_bool_config var=%s fallback=%s", name, default)
    return default


def _env_str(
    *names: str,
    default: str = "",
    environ: Optional[Mapping[str, str]] = None,
) -> str:
    for name in names:
        raw = _get_env(name, environ)
        if raw is not None and raw.strip():
            return raw.strip()
    return default


def _env_choice(
    name: str,
    default: str,
    allowed: Sequence[str],
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> str:
    raw = _get_env(name, environ)
    if raw is None or not raw.strip():
        return default
    norm = raw.strip().lower()
    if norm in allowed:
        return norm
    config_log.warning("event=invalid_choice_config var=%s fallback=%s", name, default)
    return default


def _env_int(
    name: str,
    default: int,
    *,
    min_value: Optional[int] = None,
    max_value: Optional[int] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> int:
    raw = _get_env(name, environ)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        config_log.warning("event=invalid_int_config var=%s fallback=%s", name, default)
        return default
    if (min_value is not None and val < min_value) or (max_value is not None and val > max_value):
        config_log.warning("event=out_of_range_int_config var=%s fallback=%s", name, default)
        return default
    return val


def _env_float(
    name: str,
    default: float,
    *,
    min_value: Optional[float] = None,
    max_value: Optional[float] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> float:
    raw = _get_env(name, environ)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
    except ValueError:
        config_log.warning("event=invalid_float_config var=%s fallback=%s", name, default)
        return default
    if not math.isfinite(val):
        config_log.warning("event=non_finite_float_config var=%s fallback=%s", name, default)
        return default
    if (min_value is not None and val < min_value) or (max_value is not None and val > max_value):
        config_log.warning("event=out_of_range_float_config var=%s fallback=%s", name, default)
        return default
    return val


def _env_int_clamped(
    name: str,
    default: int,
    lo: int,
    hi: int,
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> int:
    raw = _get_env(name, environ)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        config_log.warning("event=invalid_int_config var=%s fallback=%s", name, default)
        return default
    clamped = max(lo, min(hi, val))
    if clamped != val:
        config_log.warning("event=clamped_int_config var=%s clamped=%s", name, clamped)
    return clamped


def _env_float_clamped(
    name: str,
    default: float,
    lo: float,
    hi: float,
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> float:
    raw = _get_env(name, environ)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
    except ValueError:
        config_log.warning("event=invalid_float_config var=%s fallback=%s", name, default)
        return default
    if not math.isfinite(val):
        config_log.warning("event=non_finite_float_config var=%s fallback=%s", name, default)
        return default
    clamped = max(lo, min(hi, val))
    if clamped != val:
        config_log.warning("event=clamped_float_config var=%s clamped=%s", name, clamped)
    return clamped


def _env_list(
    name: str,
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> List[str]:
    raw = _get_env(name, environ) or ""
    return [v.strip() for v in raw.split(",") if v.strip()]


def _env_model_identifier(
    name: str,
    default: str,
    *,
    max_len: int = 256,
    environ: Optional[Mapping[str, str]] = None,
) -> str:
    raw = _get_env(name, environ)
    if raw is None or not raw.strip():
        return default
    clean = raw.strip()
    if (
        len(clean) > max_len
        or ".." in clean
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in clean)
    ):
        config_log.warning("event=invalid_model_config var=%s fallback_used=true", name)
        return default
    return clean


class AppConfig:
    APP_NAME: str = "AnonDoc"
    VERSION: str = "2.0.0"
    DEBUG: bool = False

    # Storage & Lifecycle
    BASE_TEMP_DIR: Path = Path("/tmp/anondoc").resolve()  # nosec B108
    JOB_TTL_SECONDS: int = 1800

    # Upload limits
    MAX_FILE_SIZE_BYTES: int = 25 * 1024 * 1024
    MAX_PAGES_LIMIT: int = 150
    MAX_PDF_OBJECTS: int = 200_000
    # Differentiated PDF raster image pixel limits (anti-decompression-bomb without blocking legitimate scans)
    MAX_IMAGE_DIMENSION: int = 32_768
    MAX_IMAGE_PIXELS_PER_IMAGE: int = 40_000_000
    MAX_IMAGE_PIXELS_PER_PAGE: int = 50_000_000
    MAX_IMAGE_PIXELS: int = 2_500_000_000

    # DOCX / ZIP limits
    MAX_DECOMPRESSED_RATIO: float = 60.0
    MAX_DOCX_UNCOMPRESSED_BYTES: int = 100 * 1024 * 1024
    MAX_ZIP_ENTRIES: int = 2000
    MAX_ZIP_ENTRY_BYTES: int = 50 * 1024 * 1024
    MAX_XML_NODES: int = 2_000_000

    # Processing / resource control
    MAX_CONCURRENT_JOBS: int = 2
    MAX_ACTIVE_JOBS: int = 100
    WORKER_TIMEOUT_SECONDS: int = 60
    WORKER_MEMORY_BYTES: int = 1024 * 1024 * 1024
    WORKER_CPU_SECONDS: int = 60
    WORKER_MAX_OUTPUT_BYTES: int = 20 * 1024 * 1024
    MAX_TEXT_BLOCK_CHARS: int = 200_000
    MAX_ENTITIES_PER_JOB: int = 5000

    # Rate limiting (per client IP, in-memory, sliding window)
    RATE_LIMIT_REQUESTS: int = 120
    RATE_LIMIT_WINDOW_SECONDS: int = 60
    UPLOAD_RATE_LIMIT: int = 10

    # Optional local semantic layer (GLiNER). Off by default: deterministic detection only.
    ENABLE_GLINER: bool = False
    GLINER_MODEL: str = DEFAULT_GLINER_MODEL
    GLINER_MODEL_REVISION: str = DEFAULT_GLINER_MODEL_REVISION
    GLINER_TIMEOUT_SECONDS: float = 180.0
    GLINER_THREADS: int = 0
    GLINER_CHUNK_WORDS: int = 260
    GLINER_CHUNK_OVERLAP_WORDS: int = 35

    # Optional local contextual disambiguation via Ollama. Off by default.
    ENABLE_OLLAMA: bool = False
    OLLAMA_BASE_URL: str = "http://127.0.0.1:11434"
    OLLAMA_MODEL: str = ""
    OLLAMA_TIMEOUT_SECONDS: float = 15.0
    OLLAMA_DOC_TIMEOUT_SECONDS: float = 60.0
    OLLAMA_CONNECT_TIMEOUT_SECONDS: float = 2.0
    OLLAMA_MAX_CONCURRENCY: int = 1
    OLLAMA_MAX_CANDIDATES_PER_DOC: int = 25
    OLLAMA_CONTEXT_WINDOW_CHARS: int = 180
    OLLAMA_ALLOW_INTERNAL_HOST: bool = False
    OLLAMA_KEEP_ALIVE: str = "30m"
    # Disambiguation policy action on authorized LOW/MEDIUM NON_PERSONAL verdicts: 'deselect' | 'filter' | 'advisory'
    OLLAMA_DISAMBIGUATION_POLICY: str = "deselect"

    # Local OCR configuration (Phase 1: local detection on scanned PDFs; no external APIs).
    ENABLE_OCR: bool = True
    OCR_ENGINE: str = "tesseract"
    OCR_LANGUAGE: str = "spa"
    OCR_DPI: int = 200
    OCR_MAX_PIXELS_PER_PAGE: int = 16_000_000
    OCR_PAGE_TIMEOUT_SECONDS: int = 20
    OCR_CONFIDENCE_THRESHOLD: float = 0.65
    OCR_MIN_READABLE_CONFIDENCE: float = 0.25
    OCR_THREADS: int = 1
    OCR_BATCH_PAGES: int = 10
    MAX_ANALYSIS_TIMEOUT_SECONDS: int = 600
    OCR_ENABLE_OSD: bool = True

    # Phase 2: Irreversible visual redaction on scanned/mixed PDFs
    VISUAL_REDACTION_DPI: int = 200
    VISUAL_REDACTION_MARGIN_PTS: float = 3.0
    VISUAL_REDACTION_BATCH_PAGES: int = 5
    MAX_ANONYMIZE_TIMEOUT_SECONDS: int = 900

    # Formats: real type is decided from content, never from client-provided MIME.
    ALLOWED_EXTENSIONS: Set[str] = {".pdf", ".docx"}

    # API & Network
    HOST: str = "127.0.0.1"
    PORT: int = 8000
    # Same-origin only by default. Example: ANONDOC_CORS_ORIGINS="https://a.example,https://b.example"
    CORS_ORIGINS: List[str] = []
    ENABLE_DOCS: bool = False

    # Redaction defaults
    DEFAULT_REDACTION_PLACEHOLDER: str = "[DATO ANONIMIZADO]"

    @classmethod
    def reload(cls, environ: Optional[Mapping[str, str]] = None) -> None:
        """Loads and validates all configuration parameters from `environ` (or `os.environ`)."""
        cls.DEBUG = _env_bool("ANONDOC_DEBUG", False, environ=environ)

        # Storage & Lifecycle
        cls.BASE_TEMP_DIR = Path(
            _env_str("ANONDOC_TEMP_DIR", default="/tmp/anondoc", environ=environ)  # nosec
        ).resolve()
        cls.JOB_TTL_SECONDS = _env_int("ANONDOC_JOB_TTL", 1800, min_value=1, environ=environ)

        # Upload limits
        cls.MAX_FILE_SIZE_BYTES = _env_int(
            "ANONDOC_MAX_FILE_SIZE", 25 * 1024 * 1024, min_value=1, environ=environ
        )
        cls.MAX_PAGES_LIMIT = _env_int("ANONDOC_MAX_PAGES", 150, min_value=1, environ=environ)
        cls.MAX_PDF_OBJECTS = _env_int("ANONDOC_MAX_PDF_OBJECTS", 200_000, min_value=1, environ=environ)
        cls.MAX_IMAGE_DIMENSION = _env_int("ANONDOC_MAX_IMAGE_DIMENSION", 32_768, min_value=1, environ=environ)
        cls.MAX_IMAGE_PIXELS_PER_IMAGE = _env_int(
            "ANONDOC_MAX_IMAGE_PIXELS_PER_IMAGE", 40_000_000, min_value=1, environ=environ
        )
        cls.MAX_IMAGE_PIXELS_PER_PAGE = _env_int(
            "ANONDOC_MAX_IMAGE_PIXELS_PER_PAGE", 50_000_000, min_value=1, environ=environ
        )
        cls.MAX_IMAGE_PIXELS = _env_int(
            "ANONDOC_MAX_IMAGE_PIXELS", 2_500_000_000, min_value=1, environ=environ
        )

        # DOCX / ZIP limits
        cls.MAX_DECOMPRESSED_RATIO = _env_float(
            "ANONDOC_MAX_ZIP_RATIO", 60.0, min_value=1.0, environ=environ
        )
        cls.MAX_DOCX_UNCOMPRESSED_BYTES = _env_int(
            "ANONDOC_MAX_DOCX_UNCOMPRESSED", 100 * 1024 * 1024, min_value=1, environ=environ
        )
        cls.MAX_ZIP_ENTRIES = _env_int("ANONDOC_MAX_ZIP_ENTRIES", 2000, min_value=1, environ=environ)
        cls.MAX_ZIP_ENTRY_BYTES = _env_int(
            "ANONDOC_MAX_ZIP_ENTRY_BYTES", 50 * 1024 * 1024, min_value=1, environ=environ
        )
        cls.MAX_XML_NODES = _env_int("ANONDOC_MAX_XML_NODES", 2_000_000, min_value=1, environ=environ)

        # Processing / resource control
        cls.MAX_CONCURRENT_JOBS = _env_int("ANONDOC_MAX_CONCURRENT_JOBS", 2, min_value=1, environ=environ)
        cls.MAX_ACTIVE_JOBS = _env_int("ANONDOC_MAX_ACTIVE_JOBS", 100, min_value=1, environ=environ)
        cls.WORKER_TIMEOUT_SECONDS = _env_int("ANONDOC_WORKER_TIMEOUT", 60, min_value=1, environ=environ)
        cls.WORKER_MEMORY_BYTES = _env_int(
            "ANONDOC_WORKER_MEMORY", 1024 * 1024 * 1024, min_value=1, environ=environ
        )
        cls.WORKER_CPU_SECONDS = _env_int("ANONDOC_WORKER_CPU", 60, min_value=1, environ=environ)
        cls.WORKER_MAX_OUTPUT_BYTES = _env_int(
            "ANONDOC_WORKER_MAX_OUTPUT", 20 * 1024 * 1024, min_value=1, environ=environ
        )
        cls.MAX_TEXT_BLOCK_CHARS = _env_int(
            "ANONDOC_MAX_TEXT_BLOCK_CHARS", 200_000, min_value=1, environ=environ
        )
        cls.MAX_ENTITIES_PER_JOB = _env_int("ANONDOC_MAX_ENTITIES", 5000, min_value=1, environ=environ)

        # Rate limiting
        cls.RATE_LIMIT_REQUESTS = _env_int("ANONDOC_RATE_LIMIT", 120, min_value=1, environ=environ)
        cls.RATE_LIMIT_WINDOW_SECONDS = _env_int("ANONDOC_RATE_WINDOW", 60, min_value=1, environ=environ)
        cls.UPLOAD_RATE_LIMIT = _env_int("ANONDOC_UPLOAD_RATE_LIMIT", 10, min_value=1, environ=environ)

        # Optional local semantic layer (GLiNER)
        cls.ENABLE_GLINER = _env_bool("ANONDOC_ENABLE_GLINER", False, environ=environ)
        cls.GLINER_MODEL = _env_model_identifier(
            "ANONDOC_GLINER_MODEL", DEFAULT_GLINER_MODEL, max_len=256, environ=environ
        )
        default_gliner_rev = (
            DEFAULT_GLINER_MODEL_REVISION if cls.GLINER_MODEL == DEFAULT_GLINER_MODEL else ""
        )
        cls.GLINER_MODEL_REVISION = _env_model_identifier(
            "ANONDOC_GLINER_MODEL_REVISION", default_gliner_rev, max_len=128, environ=environ
        )
        cls.GLINER_TIMEOUT_SECONDS = _env_float_clamped(
            "ANONDOC_GLINER_TIMEOUT", 180.0, 1.0, 600.0, environ=environ
        )
        cls.GLINER_THREADS = _env_int_clamped(
            "ANONDOC_GLINER_THREADS", 0, 0, 32, environ=environ
        )
        cls.GLINER_CHUNK_WORDS = _env_int_clamped(
            "ANONDOC_GLINER_CHUNK_WORDS", 260, 100, 320, environ=environ
        )
        cls.GLINER_CHUNK_OVERLAP_WORDS = _env_int_clamped(
            "ANONDOC_GLINER_CHUNK_OVERLAP_WORDS", 35, 0, 100, environ=environ
        )

        # Optional local contextual disambiguation via Ollama (supports legacy OLLAMA_* aliases)
        cls.ENABLE_OLLAMA = _env_bool("ANONDOC_ENABLE_OLLAMA", False, environ=environ)
        cls.OLLAMA_BASE_URL = _env_str(
            "ANONDOC_OLLAMA_BASE_URL",
            "OLLAMA_BASE_URL",
            default="http://127.0.0.1:11434",
            environ=environ,
        )
        cls.OLLAMA_MODEL = _env_str(
            "ANONDOC_OLLAMA_MODEL",
            "OLLAMA_MODEL",
            default="",
            environ=environ,
        )
        cls.OLLAMA_TIMEOUT_SECONDS = _env_float_clamped(
            "ANONDOC_OLLAMA_TIMEOUT", 15.0, 0.5, 120.0, environ=environ
        )
        cls.OLLAMA_DOC_TIMEOUT_SECONDS = _env_float_clamped(
            "ANONDOC_OLLAMA_DOC_TIMEOUT", 60.0, 1.0, 300.0, environ=environ
        )
        cls.OLLAMA_CONNECT_TIMEOUT_SECONDS = _env_float_clamped(
            "ANONDOC_OLLAMA_CONNECT_TIMEOUT", 2.0, 0.2, 15.0, environ=environ
        )
        cls.OLLAMA_MAX_CONCURRENCY = _env_int_clamped(
            "ANONDOC_OLLAMA_MAX_CONCURRENCY", 1, 1, 4, environ=environ
        )
        cls.OLLAMA_MAX_CANDIDATES_PER_DOC = _env_int_clamped(
            "ANONDOC_OLLAMA_MAX_CANDIDATES", 25, 1, 100, environ=environ
        )
        cls.OLLAMA_CONTEXT_WINDOW_CHARS = _env_int_clamped(
            "ANONDOC_OLLAMA_CONTEXT_WINDOW", 180, 40, 500, environ=environ
        )
        cls.OLLAMA_ALLOW_INTERNAL_HOST = _env_bool(
            "ANONDOC_OLLAMA_ALLOW_INTERNAL_HOST", False, environ=environ
        )
        cls.OLLAMA_KEEP_ALIVE = _env_str(
            "ANONDOC_OLLAMA_KEEP_ALIVE", default="30m", environ=environ
        )
        cls.OLLAMA_DISAMBIGUATION_POLICY = _env_choice(
            "ANONDOC_OLLAMA_POLICY", "deselect", VALID_OLLAMA_POLICIES, environ=environ
        )

        # Local OCR (Phase 1)
        cls.ENABLE_OCR = _env_bool("ANONDOC_ENABLE_OCR", True, environ=environ)
        cls.OCR_ENGINE = _env_choice(
            "ANONDOC_OCR_ENGINE", "tesseract", VALID_OCR_ENGINES, environ=environ
        )
        cls.OCR_LANGUAGE = _env_str("ANONDOC_OCR_LANG", default="spa", environ=environ)
        cls.OCR_DPI = _env_int("ANONDOC_OCR_DPI", 200, min_value=50, max_value=1200, environ=environ)
        cls.OCR_MAX_PIXELS_PER_PAGE = _env_int(
            "ANONDOC_OCR_MAX_PIXELS", 16_000_000, min_value=1, environ=environ
        )
        cls.OCR_PAGE_TIMEOUT_SECONDS = _env_int(
            "ANONDOC_OCR_PAGE_TIMEOUT", 20, min_value=1, environ=environ
        )
        cls.OCR_CONFIDENCE_THRESHOLD = _env_float(
            "ANONDOC_OCR_CONFIDENCE_THRESHOLD", 0.65, min_value=0.0, max_value=1.0, environ=environ
        )
        cls.OCR_MIN_READABLE_CONFIDENCE = _env_float(
            "ANONDOC_OCR_MIN_READABLE_CONFIDENCE", 0.25, min_value=0.0, max_value=1.0, environ=environ
        )
        cls.OCR_THREADS = _env_int("ANONDOC_OCR_THREADS", 1, min_value=1, max_value=16, environ=environ)
        cls.OCR_BATCH_PAGES = _env_int("ANONDOC_OCR_BATCH_PAGES", 10, min_value=1, environ=environ)
        cls.MAX_ANALYSIS_TIMEOUT_SECONDS = _env_int(
            "ANONDOC_MAX_ANALYSIS_TIMEOUT", 600, min_value=1, environ=environ
        )
        cls.OCR_ENABLE_OSD = _env_bool("ANONDOC_OCR_ENABLE_OSD", True, environ=environ)

        # Phase 2: Irreversible visual redaction on scanned/mixed PDFs
        cls.VISUAL_REDACTION_DPI = _env_int(
            "ANONDOC_VISUAL_REDACTION_DPI", 200, min_value=50, max_value=1200, environ=environ
        )
        cls.VISUAL_REDACTION_MARGIN_PTS = _env_float(
            "ANONDOC_VISUAL_REDACTION_MARGIN_PTS", 3.0, min_value=0.0, max_value=72.0, environ=environ
        )
        cls.VISUAL_REDACTION_BATCH_PAGES = _env_int(
            "ANONDOC_VISUAL_REDACTION_BATCH_PAGES", 5, min_value=1, environ=environ
        )
        cls.MAX_ANONYMIZE_TIMEOUT_SECONDS = _env_int(
            "ANONDOC_MAX_ANONYMIZE_TIMEOUT", 900, min_value=1, environ=environ
        )

        # API & Network
        cls.HOST = _env_str("ANONDOC_HOST", default="127.0.0.1", environ=environ)
        cls.PORT = _env_int("ANONDOC_PORT", 8000, min_value=1, max_value=65535, environ=environ)
        cls.CORS_ORIGINS = _env_list("ANONDOC_CORS_ORIGINS", environ=environ)
        cls.ENABLE_DOCS = _env_bool("ANONDOC_ENABLE_DOCS", False, environ=environ)

    @classmethod
    def validate_runtime_config(cls) -> List[str]:
        """
        Checks cross-field and optional-engine configuration invariants.
        Logs safe, PII-free diagnostics and returns a list of issue codes (empty when clean).
        """
        issues: List[str] = []
        if cls.ENABLE_OLLAMA:
            from anondoc.infrastructure.detection.ollama_client import (
                OllamaModelNotFoundError,
                OllamaSecurityError,
                validate_ollama_base_url,
                validate_ollama_model_name,
            )

            try:
                validate_ollama_base_url(
                    cls.OLLAMA_BASE_URL,
                    allow_internal_host=cls.OLLAMA_ALLOW_INTERNAL_HOST,
                )
            except OllamaSecurityError as exc:
                config_log.error("event=invalid_ollama_base_url_config error=%s", type(exc).__name__)
                issues.append("invalid_ollama_base_url")

            try:
                validate_ollama_model_name(cls.OLLAMA_MODEL)
            except OllamaModelNotFoundError:
                config_log.warning("event=invalid_ollama_model_config")
                issues.append("invalid_ollama_model")

            if cls.OLLAMA_DOC_TIMEOUT_SECONDS < cls.OLLAMA_TIMEOUT_SECONDS:
                config_log.warning("event=ollama_doc_timeout_below_request_timeout")
                issues.append("ollama_doc_timeout_below_request_timeout")

        if cls.OCR_MIN_READABLE_CONFIDENCE > cls.OCR_CONFIDENCE_THRESHOLD:
            config_log.warning("event=ocr_min_readable_above_threshold")
            issues.append("ocr_min_readable_above_threshold")

        return issues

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

    @classmethod
    def ensure_directories(cls):
        cls.BASE_TEMP_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)


AppConfig.reload()
