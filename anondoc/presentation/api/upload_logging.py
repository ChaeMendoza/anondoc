"""
Structured, privacy-safe rejection logging for POST /api/v1/documents.

Logs only sanitized operational metadata (stage, code, HTTP status, byte size,
sanitized extension/MIME, correlation ID and job ID). Never logs filenames,
document contents, Base64 payloads, hashes, tokens or Authorization headers.
"""
import logging
import re
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Tuple

UPLOAD_PATH = "/api/v1/documents"

security_log = logging.getLogger("anondoc.security")

_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,10}$")
_SAFE_MIME_RE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,63}$")
_SAFE_CORRELATION_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SAFE_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{22}$")
_SAFE_TOKEN_RE = re.compile(r"^[a-z0-9_]{1,64}$")


def is_upload_request(method: Optional[str], path: Optional[str]) -> bool:
    return (method or "").upper() == "POST" and path == UPLOAD_PATH


def sanitize_extension(filename: Optional[str]) -> str:
    """Returns a safe lowercase extension (e.g. '.pdf'), 'none', or 'invalid'. Never returns stems or PII."""
    if not filename:
        return "none"
    base = re.split(r"[\\/]", filename)[-1].strip()
    if not base:
        return "none"
    suffix = Path(base).suffix
    if not suffix:
        return "none"
    lowered = suffix.lower()
    if _SAFE_EXT_RE.fullmatch(lowered):
        return lowered
    return "invalid"


def sanitize_mime(raw_content_type: Optional[str]) -> str:
    """Returns a safe lowercase MIME base type (without parameters), 'none', or 'invalid'."""
    if not raw_content_type:
        return "none"
    if isinstance(raw_content_type, bytes):
        try:
            raw_content_type = raw_content_type.decode("latin-1")
        except Exception:  # noqa: BLE001
            return "invalid"
    media_type = raw_content_type.split(";", 1)[0].strip().lower()
    if not media_type:
        return "none"
    if _SAFE_MIME_RE.fullmatch(media_type):
        return media_type
    return "invalid"


def _lookup_header(headers: Any, name: str) -> Optional[str]:
    target = name.lower()
    if isinstance(headers, Mapping):
        for k, v in headers.items():
            key = k.decode("latin-1").lower() if isinstance(k, bytes) else str(k).lower()
            if key == target:
                return v.decode("latin-1") if isinstance(v, bytes) else str(v)
        return None
    if isinstance(headers, Iterable):
        for item in headers:
            if not isinstance(item, Tuple) or len(item) != 2:
                continue
            k, v = item
            key = k.decode("latin-1").lower() if isinstance(k, bytes) else str(k).lower()
            if key == target:
                return v.decode("latin-1") if isinstance(v, bytes) else str(v)
    return None


def extract_correlation_id(headers: Any) -> str:
    """Extracts and validates X-Correlation-ID or X-Request-ID. Returns 'none' if absent, 'invalid' if unsafe."""
    raw = _lookup_header(headers, "x-correlation-id")
    if raw is None or raw == "":
        raw = _lookup_header(headers, "x-request-id")
    if raw is None or raw == "":
        return "none"
    if _SAFE_CORRELATION_RE.fullmatch(raw):
        return raw
    return "invalid"


def extract_raw_content_type(headers: Any) -> Optional[str]:
    return _lookup_header(headers, "content-type")


def parse_content_length(raw_value: Optional[Any]) -> Optional[int]:
    if raw_value is None:
        return None
    try:
        if isinstance(raw_value, bytes):
            raw_value = raw_value.decode("latin-1")
        val = int(raw_value)
    except (ValueError, TypeError):
        return None
    return val if val >= 0 else None


def classify_multipart_http_error(detail: Any) -> str:
    """Maps Starlette multipart 400 error details to stable internal log codes without altering HTTP responses."""
    text = str(detail or "").lower()
    if "missing boundary" in text:
        return "multipart_missing_boundary"
    if "invalid multipart" in text:
        return "multipart_invalid_data"
    if "content-disposition" in text and "name" in text:
        return "multipart_missing_field_name"
    if "too many files" in text:
        return "multipart_too_many_files"
    if "too many fields" in text:
        return "multipart_too_many_fields"
    if "exceeded maximum size" in text:
        return "multipart_part_too_large"
    if "error parsing the body" in text:
        return "multipart_body_parse_error"
    return "http_error"


def init_upload_metadata(request: Any) -> None:
    """Initializes sanitized request-level metadata on request.state for POST /api/v1/documents."""
    request.state.upload_meta = {
        "size_bytes": parse_content_length(request.headers.get("content-length")),
        "declared_ext": "none",
        "content_type": sanitize_mime(request.headers.get("content-type")),
        "correlation_id": extract_correlation_id(request.headers),
    }
    request.state.upload_rejection_logged = False


def set_upload_metadata(
    request: Any,
    *,
    size_bytes: Optional[int] = None,
    filename: Optional[str] = None,
    content_type: Optional[str] = None,
) -> None:
    """Enriches request.state.upload_meta once multipart file metadata and size are available."""
    meta = getattr(request.state, "upload_meta", None)
    if meta is None:
        init_upload_metadata(request)
        meta = request.state.upload_meta
    if size_bytes is not None:
        meta["size_bytes"] = size_bytes
    meta["declared_ext"] = sanitize_extension(filename)
    meta["content_type"] = sanitize_mime(content_type)


def log_upload_rejection(
    *,
    stage: str,
    code: str,
    status_code: int,
    size_bytes: Optional[int] = None,
    declared_ext: str = "none",
    content_type: str = "none",
    correlation_id: str = "none",
    job_id: Optional[str] = None,
) -> None:
    """Emits a single structured warning event on anondoc.security with strictly sanitized fields."""
    safe_stage = stage if _SAFE_TOKEN_RE.fullmatch(stage or "") else "unknown"
    safe_code = code if _SAFE_TOKEN_RE.fullmatch(code or "") else "unknown"
    safe_size = str(size_bytes) if isinstance(size_bytes, int) and size_bytes >= 0 else "unknown"
    safe_ext = declared_ext if (declared_ext in ("none", "invalid") or _SAFE_EXT_RE.fullmatch(declared_ext or "")) else "invalid"
    safe_mime = content_type if (content_type in ("none", "invalid") or _SAFE_MIME_RE.fullmatch(content_type or "")) else "invalid"
    safe_corr = correlation_id if (correlation_id in ("none", "invalid") or _SAFE_CORRELATION_RE.fullmatch(correlation_id or "")) else "invalid"
    safe_job = job_id if (job_id and _SAFE_JOB_ID_RE.fullmatch(job_id)) else "none"

    security_log.warning(
        "event=upload_rejected stage=%s code=%s status=%d size_bytes=%s "
        "declared_ext=%s content_type=%s correlation_id=%s job=%s",
        safe_stage,
        safe_code,
        int(status_code),
        safe_size,
        safe_ext,
        safe_mime,
        safe_corr,
        safe_job,
    )


def log_upload_rejection_from_request(
    request: Any,
    *,
    stage: str,
    code: str,
    status_code: int,
    job_id: Optional[str] = None,
) -> None:
    """Logs an upload rejection at most once per HTTP request using sanitized request metadata."""
    if not is_upload_request(request.method, request.url.path):
        return
    if getattr(request.state, "upload_rejection_logged", False):
        return
    request.state.upload_rejection_logged = True

    meta = getattr(request.state, "upload_meta", None)
    if meta is None:
        meta = {
            "size_bytes": parse_content_length(request.headers.get("content-length")),
            "declared_ext": "none",
            "content_type": sanitize_mime(request.headers.get("content-type")),
            "correlation_id": extract_correlation_id(request.headers),
        }

    log_upload_rejection(
        stage=stage,
        code=code,
        status_code=status_code,
        size_bytes=meta.get("size_bytes"),
        declared_ext=meta.get("declared_ext", "none"),
        content_type=meta.get("content_type", "none"),
        correlation_id=meta.get("correlation_id", "none"),
        job_id=job_id,
    )
