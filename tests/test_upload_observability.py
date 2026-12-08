"""
Observability and privacy regression tests for POST /api/v1/documents rejections.

Verifies that every rejection stage emits exactly one structured, sanitized event
on `anondoc.security`, preserves HTTP status/JSON contracts, and never logs PII,
filenames, document content, Base64 payloads, tokens or Authorization headers.
"""
import asyncio
import base64
import logging
import re

import pymupdf
import pytest

from anondoc.application.job_manager import job_manager
from anondoc.config import AppConfig
from anondoc.infrastructure.sandbox import runner
from anondoc.main import app
from anondoc.presentation.api.middleware import BodySizeLimitMiddleware
from anondoc.presentation.api.upload_logging import (
    classify_multipart_http_error,
    extract_correlation_id,
    sanitize_extension,
    sanitize_mime,
)

from conftest import DOCX_MIME, FAKE_EMAIL, FAKE_ID, make_docx, make_pdf, rewrite_zip, upload, upload_ok

JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{22}$")


def _rejection_records(caplog):
    return [
        r for r in caplog.records
        if r.name == "anondoc.security" and "event=upload_rejected" in r.getMessage()
    ]


def _parse_kv(message: str) -> dict:
    return dict(part.split("=", 1) for part in message.split() if "=" in part)


async def _asgi_post_upload(headers, body: bytes = b""):
    """Invokes the ASGI app directly for raw header/streaming edge cases (e.g. invalid Content-Length)."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/v1/documents",
        "raw_path": b"/api/v1/documents",
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }
    sent = []
    chunks = [body] if body else [b""]

    async def receive():
        if chunks:
            return {"type": "http.request", "body": chunks.pop(0), "more_body": bool(chunks)}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    raw_body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, raw_body


# ------------------------------------------------------------------ unit: sanitizers
@pytest.mark.parametrize("filename,expected", [
    (None, "none"),
    ("", "none"),
    ("   ", "none"),
    ("Factura 001", "none"),
    (".pdf", "none"),
    ("contrato.pdf", ".pdf"),
    ("/ruta/interna/CONTRATO.PDF", ".pdf"),
    ("C:\\docs\\informe.Docx", ".docx"),
    ("archivo.bin", ".bin"),
    ("Dr. Juan Perez 1710034065", "invalid"),
    ("x.pdf\r\nstage=fake", "invalid"),
    ("x.superlongextensionname", "invalid"),
])
def test_sanitize_extension(filename, expected):
    assert sanitize_extension(filename) == expected


@pytest.mark.parametrize("raw_mime,expected", [
    (None, "none"),
    ("", "none"),
    ("application/pdf", "application/pdf"),
    ("Application/PDF; charset=utf-8", "application/pdf"),
    ("multipart/form-data; boundary=----WebKitFormBoundary", "multipart/form-data"),
    (DOCX_MIME, DOCX_MIME),
    ("not-a-mime", "invalid"),
    ("application/pdf\nINJECTED=1", "invalid"),
    ("text/plain with spaces", "invalid"),
])
def test_sanitize_mime(raw_mime, expected):
    assert sanitize_mime(raw_mime) == expected


@pytest.mark.parametrize("headers,expected", [
    ({}, "none"),
    ({"X-Correlation-ID": ""}, "none"),
    ({"X-Correlation-ID": "odoo-req_2026.01-abc"}, "odoo-req_2026.01-abc"),
    ({"X-Request-ID": "req-998877"}, "req-998877"),
    ({"X-Correlation-ID": "corr-1", "X-Request-ID": "req-2"}, "corr-1"),
    ({"X-Correlation-ID": "bad value with spaces"}, "invalid"),
    ({"X-Correlation-ID": "bad\nline=injected"}, "invalid"),
    ({"X-Correlation-ID": "a" * 65}, "invalid"),
])
def test_extract_correlation_id(headers, expected):
    assert extract_correlation_id(headers) == expected


@pytest.mark.parametrize("detail,expected", [
    ("Missing boundary in multipart.", "multipart_missing_boundary"),
    ("Invalid multipart data.", "multipart_invalid_data"),
    ('The Content-Disposition header field "name" must be provided.', "multipart_missing_field_name"),
    ("Too many files. Maximum number of files is 1000.", "multipart_too_many_files"),
    ("Too many fields. Maximum number of fields is 1000.", "multipart_too_many_fields"),
    ("Part exceeded maximum size of 1024KB.", "multipart_part_too_large"),
    ("There was an error parsing the body", "multipart_body_parse_error"),
    ("Other error", "http_error"),
])
def test_classify_multipart_http_error(detail, expected):
    assert classify_multipart_http_error(detail) == expected


# ------------------------------------------------------------------ format_validation
def test_log_format_validation_base64_payload_odoo_case(client, caplog):
    caplog.set_level(logging.WARNING, logger="anondoc.security")
    b64_pdf = base64.b64encode(make_pdf())
    res = client.post(
        "/api/v1/documents",
        files={"file": ("factura.pdf", b64_pdf, "application/pdf")},
        headers={"X-Correlation-ID": "odoo-b64-001"},
    )
    assert res.status_code == 400
    assert res.json() == {
        "detail": "Formato no reconocido. Solo se admiten PDF y DOCX.",
        "code": "unsupported_format",
    }
    recs = _rejection_records(caplog)
    assert len(recs) == 1
    kv = _parse_kv(recs[0].getMessage())
    assert kv == {
        "event": "upload_rejected",
        "stage": "format_validation",
        "code": "unsupported_format",
        "status": "400",
        "size_bytes": str(len(b64_pdf)),
        "declared_ext": ".pdf",
        "content_type": "application/pdf",
        "correlation_id": "odoo-b64-001",
        "job": "none",
    }
    assert "JVBERi0" not in recs[0].getMessage()


def test_log_format_validation_missing_extension_odoo_case(client, caplog):
    caplog.set_level(logging.WARNING, logger="anondoc.security")
    pdf = make_pdf()
    res = client.post(
        "/api/v1/documents",
        files={"file": ("Factura 001", pdf, "application/pdf")},
        headers={"X-Request-ID": "odoo-ext-002"},
    )
    assert res.status_code == 400
    assert res.json()["code"] == "extension_mismatch"
    recs = _rejection_records(caplog)
    assert len(recs) == 1
    kv = _parse_kv(recs[0].getMessage())
    assert kv["stage"] == "format_validation"
    assert kv["code"] == "extension_mismatch"
    assert kv["status"] == "400"
    assert kv["size_bytes"] == str(len(pdf))
    assert kv["declared_ext"] == "none"
    assert kv["content_type"] == "application/pdf"
    assert kv["correlation_id"] == "odoo-ext-002"
    assert kv["job"] == "none"
    assert "Factura" not in recs[0].getMessage()


def test_log_format_validation_empty_file(client, caplog):
    caplog.set_level(logging.WARNING, logger="anondoc.security")
    res = upload(client, "vacio.pdf", b"", "application/pdf")
    assert res.status_code == 400 and res.json()["code"] == "empty_file"
    recs = _rejection_records(caplog)
    assert len(recs) == 1
    kv = _parse_kv(recs[0].getMessage())
    assert kv["stage"] == "format_validation"
    assert kv["code"] == "empty_file"
    assert kv["status"] == "400"
    assert kv["size_bytes"] == "0"
    assert kv["declared_ext"] == ".pdf"
    assert kv["content_type"] == "application/pdf"
    assert kv["job"] == "none"


# ------------------------------------------------------------------ multipart_parse
def test_log_multipart_missing_boundary(client, caplog):
    caplog.set_level(logging.WARNING, logger="anondoc.security")
    res = client.post(
        "/api/v1/documents",
        content=b"raw-body",
        headers={
            "Content-Type": "multipart/form-data",
            "X-Correlation-ID": "odoo-mp-001",
        },
    )
    assert res.status_code == 400
    assert res.json() == {"detail": "Missing boundary in multipart.", "code": "http_error"}
    recs = _rejection_records(caplog)
    assert len(recs) == 1
    kv = _parse_kv(recs[0].getMessage())
    assert kv["stage"] == "multipart_parse"
    assert kv["code"] == "multipart_missing_boundary"
    assert kv["status"] == "400"
    assert kv["size_bytes"] == "8"
    assert kv["declared_ext"] == "none"
    assert kv["content_type"] == "multipart/form-data"
    assert kv["correlation_id"] == "odoo-mp-001"
    assert kv["job"] == "none"


def test_log_multipart_missing_field_name(client, caplog):
    caplog.set_level(logging.WARNING, logger="anondoc.security")
    body = b"--abc\r\nContent-Disposition: form-data\r\n\r\nhola\r\n--abc--\r\n"
    res = client.post(
        "/api/v1/documents",
        content=body,
        headers={"Content-Type": "multipart/form-data; boundary=abc"},
    )
    assert res.status_code == 400 and res.json()["code"] == "http_error"
    recs = _rejection_records(caplog)
    assert len(recs) == 1
    kv = _parse_kv(recs[0].getMessage())
    assert kv["stage"] == "multipart_parse"
    assert kv["code"] == "multipart_missing_field_name"
    assert kv["status"] == "400"


def test_log_multipart_part_without_filename_over_1mb(client, caplog):
    caplog.set_level(logging.WARNING, logger="anondoc.security")
    big = b"A" * (1024 * 1024 + 10)
    body = b"--abc\r\nContent-Disposition: form-data; name=\"file\"\r\n\r\n" + big + b"\r\n--abc--\r\n"
    res = client.post(
        "/api/v1/documents",
        content=body,
        headers={"Content-Type": "multipart/form-data; boundary=abc"},
    )
    assert res.status_code == 400 and res.json()["code"] == "http_error"
    recs = _rejection_records(caplog)
    assert len(recs) == 1
    kv = _parse_kv(recs[0].getMessage())
    assert kv["stage"] == "multipart_parse"
    assert kv["code"] == "multipart_part_too_large"
    assert kv["status"] == "400"


# ------------------------------------------------------------------ http_middleware & size_limit
def test_log_http_middleware_invalid_content_length(caplog):
    caplog.set_level(logging.WARNING, logger="anondoc.security")
    status, raw_body = asyncio.run(
        _asgi_post_upload(
            headers=[
                (b"content-length", b"not-an-int"),
                (b"content-type", b"multipart/form-data; boundary=x"),
                (b"x-correlation-id", b"odoo-cl-001"),
            ],
        )
    )
    assert status == 400
    assert b'"code":"bad_request"' in raw_body
    recs = _rejection_records(caplog)
    assert len(recs) == 1
    kv = _parse_kv(recs[0].getMessage())
    assert kv == {
        "event": "upload_rejected",
        "stage": "http_middleware",
        "code": "bad_request",
        "status": "400",
        "size_bytes": "unknown",
        "declared_ext": "none",
        "content_type": "multipart/form-data",
        "correlation_id": "odoo-cl-001",
        "job": "none",
    }


def test_log_size_limit_middleware_declared_and_streaming(client, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="anondoc.security")
    monkeypatch.setattr(AppConfig, "MAX_FILE_SIZE_BYTES", 1000)

    res = client.post(
        "/api/v1/documents",
        content=b"x" * (2 * 1024 * 1024),
        headers={
            "Content-Type": "multipart/form-data; boundary=x",
            "X-Correlation-ID": "odoo-sz-001",
        },
    )
    assert res.status_code == 413 and res.json()["code"] == "request_too_large"
    recs = _rejection_records(caplog)
    assert len(recs) == 1
    kv = _parse_kv(recs[0].getMessage())
    assert kv["stage"] == "size_limit"
    assert kv["code"] == "request_too_large"
    assert kv["status"] == "413"
    assert kv["size_bytes"] == str(2 * 1024 * 1024)
    assert kv["correlation_id"] == "odoo-sz-001"

    caplog.clear()

    async def _consuming_app(scope, receive, send):
        while True:
            msg = await receive()
            if not msg.get("more_body", False):
                break

    middleware_app = BodySizeLimitMiddleware(_consuming_app)
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/documents",
        "headers": [
            (b"content-type", b"multipart/form-data; boundary=x"),
            (b"x-correlation-id", b"odoo-sz-stream"),
        ],
    }
    sent = []
    chunks = [b"y" * (2 * 1024 * 1024)]

    async def receive():
        if chunks:
            return {"type": "http.request", "body": chunks.pop(0), "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(middleware_app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    raw_body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    assert status == 413 and b'"code":"request_too_large"' in raw_body
    recs = _rejection_records(caplog)
    assert len(recs) == 1
    kv = _parse_kv(recs[0].getMessage())
    assert kv["stage"] == "size_limit"
    assert kv["code"] == "request_too_large"
    assert kv["status"] == "413"
    assert kv["size_bytes"] == str(2 * 1024 * 1024)
    assert kv["correlation_id"] == "odoo-sz-stream"


def test_log_size_limit_file_too_large_in_route(client, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="anondoc.security")
    monkeypatch.setattr(AppConfig, "MAX_FILE_SIZE_BYTES", 100)
    res = client.post(
        "/api/v1/documents",
        files={"file": ("grande.pdf", make_pdf(), "application/pdf")},
        headers={"X-Correlation-ID": "odoo-sz-002"},
    )
    assert res.status_code == 413 and res.json()["code"] == "file_too_large"
    recs = _rejection_records(caplog)
    assert len(recs) == 1
    kv = _parse_kv(recs[0].getMessage())
    assert kv["stage"] == "size_limit"
    assert kv["code"] == "file_too_large"
    assert kv["status"] == "413"
    assert kv["size_bytes"] == "101"
    assert kv["declared_ext"] == ".pdf"
    assert kv["content_type"] == "application/pdf"
    assert kv["correlation_id"] == "odoo-sz-002"
    assert kv["job"] == "none"


# ------------------------------------------------------------------ request_validation
def test_log_request_validation_missing_file_field(client, caplog):
    caplog.set_level(logging.WARNING, logger="anondoc.security")
    res = client.post(
        "/api/v1/documents",
        json={"documento": "base64data"},
        headers={"X-Correlation-ID": "odoo-val-001"},
    )
    assert res.status_code == 422
    assert res.json() == {"detail": "Solicitud inválida.", "code": "validation_error", "fields": ["body.file"]}
    recs = _rejection_records(caplog)
    assert len(recs) == 1
    kv = _parse_kv(recs[0].getMessage())
    assert kv["stage"] == "request_validation"
    assert kv["code"] == "validation_error"
    assert kv["status"] == "422"
    assert kv["declared_ext"] == "none"
    assert kv["content_type"] == "application/json"
    assert kv["correlation_id"] == "odoo-val-001"
    assert kv["job"] == "none"


# ------------------------------------------------------------------ security_inspection
def test_log_security_inspection_pdf_active_content_preserves_job_id_and_no_duplicates(client, caplog):
    caplog.set_level(logging.WARNING, logger="anondoc.security")
    doc = pymupdf.open()
    doc.new_page()
    doc.xref_set_key(doc.pdf_catalog(), "OpenAction", "<</S/JavaScript/JS (app.alert\\(1\\))>>")
    data = doc.tobytes()
    doc.close()

    res = client.post(
        "/api/v1/documents",
        files={"file": ("reporte_odoo.pdf", data, "application/pdf")},
        headers={"X-Correlation-ID": "odoo-sec-001"},
    )
    assert res.status_code == 400 and res.json()["code"] == "pdf_active_content"
    recs = _rejection_records(caplog)
    assert len(recs) == 1
    kv = _parse_kv(recs[0].getMessage())
    assert kv["stage"] == "security_inspection"
    assert kv["code"] == "pdf_active_content"
    assert kv["status"] == "400"
    assert kv["size_bytes"] == str(len(data))
    assert kv["declared_ext"] == ".pdf"
    assert kv["content_type"] == "application/pdf"
    assert kv["correlation_id"] == "odoo-sec-001"
    assert JOB_ID_RE.fullmatch(kv["job"])


def test_log_security_inspection_docx_macro(client, caplog):
    caplog.set_level(logging.WARNING, logger="anondoc.security")
    macro_docx = rewrite_zip(make_docx(), extra={"word/vbaProject.bin": b"x"})
    res = upload(client, "macro.docx", macro_docx, DOCX_MIME)
    assert res.status_code == 400 and res.json()["code"] == "docx_active_content"
    recs = _rejection_records(caplog)
    assert len(recs) == 1
    kv = _parse_kv(recs[0].getMessage())
    assert kv["stage"] == "security_inspection"
    assert kv["code"] == "docx_active_content"
    assert kv["status"] == "400"
    assert kv["declared_ext"] == ".docx"
    assert kv["content_type"] == DOCX_MIME
    assert JOB_ID_RE.fullmatch(kv["job"])


# ------------------------------------------------------------------ rate_limit & capacity
def test_log_rate_limit_on_upload(client, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="anondoc.security")
    monkeypatch.setattr(AppConfig, "UPLOAD_RATE_LIMIT", 1)
    assert upload(client, "a.pdf", b"nope").status_code == 400
    caplog.clear()

    res = client.post(
        "/api/v1/documents",
        files={"file": ("b.pdf", b"nope", "application/pdf")},
        headers={"X-Correlation-ID": "odoo-rl-001"},
    )
    assert res.status_code == 429 and res.json()["code"] == "rate_limited"
    recs = _rejection_records(caplog)
    assert len(recs) == 1
    kv = _parse_kv(recs[0].getMessage())
    assert kv["stage"] == "rate_limit"
    assert kv["code"] == "rate_limited"
    assert kv["status"] == "429"
    assert kv["correlation_id"] == "odoo-rl-001"
    assert kv["job"] == "none"


def test_log_capacity_server_busy_and_job_limit(client, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="anondoc.security")
    monkeypatch.setattr(runner, "ACQUIRE_TIMEOUT_SECONDS", 0.05)
    slots = [runner._slots.acquire() for _ in range(AppConfig.MAX_CONCURRENT_JOBS)]
    try:
        res = client.post(
            "/api/v1/documents",
            files={"file": ("doc.docx", make_docx(), DOCX_MIME)},
            headers={"X-Correlation-ID": "odoo-cap-busy"},
        )
        assert res.status_code == 503 and res.json()["code"] == "server_busy"
    finally:
        for _ in slots:
            runner._slots.release()

    recs = _rejection_records(caplog)
    assert len(recs) == 1
    kv = _parse_kv(recs[0].getMessage())
    assert kv["stage"] == "capacity"
    assert kv["code"] == "server_busy"
    assert kv["status"] == "503"
    assert kv["declared_ext"] == ".docx"
    assert kv["correlation_id"] == "odoo-cap-busy"
    assert JOB_ID_RE.fullmatch(kv["job"])

    caplog.clear()
    monkeypatch.setattr(AppConfig, "MAX_ACTIVE_JOBS", job_manager.count_active())
    res = client.post(
        "/api/v1/documents",
        files={"file": ("doc.docx", make_docx(), DOCX_MIME)},
        headers={"X-Correlation-ID": "odoo-cap-jobs"},
    )
    assert res.status_code == 503 and res.json()["code"] == "capacity"
    recs = _rejection_records(caplog)
    assert len(recs) == 1
    kv = _parse_kv(recs[0].getMessage())
    assert kv["stage"] == "capacity"
    assert kv["code"] == "capacity"
    assert kv["status"] == "503"
    assert kv["correlation_id"] == "odoo-cap-jobs"
    assert JOB_ID_RE.fullmatch(kv["job"])


# ------------------------------------------------------------------ privacy & scope isolation
def test_rejection_logs_never_leak_pii_filename_base64_or_tokens(client, caplog):
    caplog.set_level(logging.DEBUG)
    secret_token = "Bearer super-secret-odoo-token-999999"
    sensitive_filename = f"Dr. Juan Perez {FAKE_ID}"
    b64_payload = base64.b64encode(f"Cédula {FAKE_ID} correo {FAKE_EMAIL}".encode())

    res = client.post(
        "/api/v1/documents",
        files={"file": (sensitive_filename, b64_payload, "application/pdf")},
        headers={
            "Authorization": secret_token,
            "X-Correlation-ID": "bad\ncorr with spaces",
        },
    )
    assert res.status_code == 400 and res.json()["code"] == "unsupported_format"

    # Also test extension_mismatch with sensitive filename containing a dot and PII
    res2 = client.post(
        "/api/v1/documents",
        files={"file": (sensitive_filename, make_pdf(), "application/pdf")},
        headers={"Authorization": secret_token},
    )
    assert res2.status_code == 400 and res2.json()["code"] == "extension_mismatch"

    recs = _rejection_records(caplog)
    assert len(recs) == 2
    assert _parse_kv(recs[0].getMessage())["declared_ext"] == "invalid"
    assert _parse_kv(recs[0].getMessage())["correlation_id"] == "invalid"
    assert _parse_kv(recs[1].getMessage())["declared_ext"] == "invalid"

    for forbidden in (
        "Juan",
        "Perez",
        FAKE_ID,
        FAKE_EMAIL,
        secret_token,
        "super-secret-odoo-token-999999",
        b64_payload.decode(),
    ):
        assert forbidden not in caplog.text


def test_other_endpoints_do_not_emit_upload_rejected(client, caplog):
    job_id, h = upload_ok(client)
    caplog.set_level(logging.WARNING, logger="anondoc.security")
    caplog.clear()

    assert client.get(f"/api/v1/documents/{job_id}/analysis").status_code == 404
    assert client.post(f"/api/v1/documents/{job_id}/analyze", headers=h).status_code == 200
    assert client.patch(
        f"/api/v1/documents/{job_id}/detections",
        headers=h,
        json={"entities": [{"category": "INVALID_CAT", "original_text": "abc"}]},
    ).status_code == 422

    assert _rejection_records(caplog) == []
