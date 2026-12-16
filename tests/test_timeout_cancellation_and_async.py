"""
Regression tests for timeout cooperative cancellation, Ollama counter invariants,
truthful partial/degraded outcome reporting, and non-blocking async analysis API.
"""
import io
import json
import logging
import threading
import time
from typing import List, Optional, Tuple
from unittest.mock import MagicMock

import docx
import pytest
from fastapi.testclient import TestClient

from anondoc.application.use_cases import DocumentUseCases
from anondoc.domain.entities import (
    DetectionConfidence,
    EntityCategory,
    JobStatus,
    PIIEntity,
)
from anondoc.domain.interfaces import IPIIDetector
from anondoc.infrastructure.detection.composite_detector import CompositePIIDetector
from anondoc.infrastructure.detection.gliner_detector import GLiNERDetector
from anondoc.infrastructure.detection.ollama_client import (
    OllamaHttpClient,
    OllamaTimeoutError,
)
from anondoc.infrastructure.detection.ollama_disambiguator import OllamaContextualDisambiguator
from anondoc.main import app
from anondoc.presentation.api import routes


def _build_docx(paragraphs: List[str]) -> bytes:
    d = docx.Document()
    for p in paragraphs:
        d.add_paragraph(p)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def _tags_body(models: List[str]) -> bytes:
    return json.dumps({"models": [{"name": m, "model": m} for m in models]}).encode("utf-8")


def _chat_body(verdict: str, reason_code: str, confidence: float = 0.92) -> bytes:
    content = json.dumps({"verdict": verdict, "reason_code": reason_code, "confidence": confidence})
    return json.dumps({"model": "llama3.2:3b", "message": {"role": "assistant", "content": content}}).encode("utf-8")


@pytest.fixture
def swap_detector():
    orig = routes.use_cases.detector

    def _swap(det):
        routes.use_cases.detector = det

    yield _swap
    routes.use_cases.detector = orig


def test_gliner_cooperative_cancellation_stops_remaining_chunks_and_releases_slot():
    """On GLiNER timeout, cooperative cancellation halts remaining chunks promptly and frees _admission_slot."""
    detector = GLiNERDetector.__new__(GLiNERDetector)
    detector.model_name = "mock-gliner"
    detector.revision = ""
    detector.threshold = 0.5
    detector.labels_map = {"persona": EntityCategory.PERSON}
    detector.labels = ["persona"]
    detector.device = "cpu"
    detector.local_files_only = True
    detector.inference_timeout_seconds = 0.15
    detector._last_inference_error = None
    detector._admission_slot = threading.Semaphore(1)
    import concurrent.futures

    detector._executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)

    calls = {"count": 0}
    fake_model = MagicMock()

    def slow_predict(text, labels, threshold=0.5, flat_ner=True):
        calls["count"] += 1
        time.sleep(0.10)
        return []

    fake_model.predict_entities.side_effect = slow_predict
    detector._model = fake_model

    blocks = [{"text": f"Bloque {i} con texto de prueba para cancelar.", "page_or_section": str(i + 1)} for i in range(10)]

    try:
        with pytest.raises(TimeoutError):
            detector.detect_entities(blocks)

        # Wait briefly for the single in-flight chunk (0.10s) to exit cleanly
        time.sleep(0.25)
        assert calls["count"] <= 2, f"Se esperaba cancelación temprana, pero ejecutó {calls['count']} chunks"
        # Admission slot must be released cleanly so subsequent calls are not permanently blocked
        acquired = detector._admission_slot.acquire(blocking=False)
        assert acquired is True
        detector._admission_slot.release()
    finally:
        detector.close()


def test_ollama_counter_invariant_separates_cache_hits_from_attempted_and_succeeded():
    """Cache hits must never inflate `succeeded` above `attempted`."""
    http_calls = {"chat": 0}

    def transport(method: str, url: str, body: Optional[bytes], timeout_s: float) -> Tuple[int, bytes]:
        if url.endswith("/api/tags"):
            return 200, _tags_body(["llama3.2:3b"])
        http_calls["chat"] += 1
        return 200, _chat_body("NON_PERSONAL", "institution_or_organization", 0.91)

    client = OllamaHttpClient(base_url="http://127.0.0.1:11434", availability_cache_ttl_s=0.0, transport=transport)
    disamb = OllamaContextualDisambiguator(model="llama3.2:3b", client=client)

    # 5 identical repeated phrases -> 1 real HTTP call + 4 cache hits
    candidates = [
        (
            PIIEntity(
                category=EntityCategory.PERSON,
                original_text="Defensoría del Pueblo",
                start_char=0,
                end_char=21,
                confidence=DetectionConfidence.LOW,
                context="La Defensoría del Pueblo resolvió.",
                page_or_section=str(i + 1),
            ),
            "La Defensoría del Pueblo resolvió.",
        )
        for i in range(5)
    ]

    decisions = disamb.disambiguate_candidates(candidates)
    stats = disamb.last_call_stats

    assert len(decisions) == 5
    assert http_calls["chat"] == 1
    assert stats["attempted"] == 1
    assert stats["succeeded"] == 1
    assert stats["cache_hits"] == 4
    assert stats["errors"] == 0
    assert stats["attempted"] == stats["succeeded"] + stats["errors"]


def test_gliner_timeout_reports_partial_not_ok_and_preserves_deterministic_entities(swap_detector, caplog):
    """When GLiNER times out, analysis must be marked partial (never result=ok) while keeping deterministic entities."""
    sem = MagicMock(spec=IPIIDetector)
    sem.name = "gliner"
    sem.is_ready = True
    sem.detect_entities.side_effect = TimeoutError("Inferencia GLiNER excedió el tiempo límite")
    swap_detector(CompositePIIDetector(semantic_detector=sem, disambiguator=None))

    api = TestClient(app)
    doc_bytes = _build_docx(["El ciudadano Carlos Alberto Mendoza con cédula 1710034065 presentó una solicitud."])
    up = api.post(
        "/api/v1/documents",
        files={"file": ("gliner_timeout.docx", doc_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert up.status_code == 201
    job_id = up.json()["job_id"]
    hdr = {"Authorization": f"Bearer {up.json()['access_token']}"}

    with caplog.at_level(logging.INFO, logger="anondoc.ops"):
        resp = api.post(f"/api/v1/documents/{job_id}/analyze", headers=hdr)
    assert resp.status_code == 200
    body = resp.json()

    assert body["analysis_partial"] is True
    assert body["analysis_outcome"] == "partial"
    assert "gliner" in body["degraded_engines"]
    assert "deterministic" in body["active_engines"]
    # Deterministic entities (cédula) must be preserved
    texts = {e["original_text"] for e in body["entities"]}
    assert "1710034065" in texts
    # Ops log must log result=partial, NOT result=ok
    assert any("op=analyze" in r.message and "result=partial" in r.message for r in caplog.records)
    assert not any("op=analyze" in r.message and "result=ok" in r.message for r in caplog.records)


def test_ollama_timeout_and_connection_failure_report_degraded_and_preserve_gliner(swap_detector, caplog):
    """When Ollama times out or fails to connect, GLiNER + deterministic entities remain intact and outcome=degraded."""
    sem = MagicMock(spec=IPIIDetector)
    sem.name = "gliner"
    sem.is_ready = True
    sem.detect_entities.return_value = []

    def fail_transport(method: str, url: str, body: Optional[bytes], timeout_s: float):
        if url.endswith("/api/tags"):
            return 200, _tags_body(["llama3.2:3b"])
        raise OllamaTimeoutError("timeout simulado")

    client = OllamaHttpClient(base_url="http://127.0.0.1:11434", availability_cache_ttl_s=0.0, transport=fail_transport)
    disamb = OllamaContextualDisambiguator(model="llama3.2:3b", client=client)
    swap_detector(CompositePIIDetector(semantic_detector=sem, disambiguator=disamb))

    api = TestClient(app)
    doc_bytes = _build_docx(["Comparece Juan Pérez con cédula 1710034065 ante la entidad."])
    up = api.post(
        "/api/v1/documents",
        files={"file": ("ollama_timeout.docx", doc_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert up.status_code == 201
    job_id = up.json()["job_id"]
    hdr = {"Authorization": f"Bearer {up.json()['access_token']}"}

    with caplog.at_level(logging.INFO, logger="anondoc.ops"):
        resp = api.post(f"/api/v1/documents/{job_id}/analyze", headers=hdr)
    assert resp.status_code == 200
    body = resp.json()

    assert body["analysis_partial"] is False
    assert body["analysis_outcome"] == "degraded"
    assert body["degraded_engines"] == ["ollama"]
    assert "deterministic" in body["active_engines"]
    assert "gliner" in body["active_engines"]
    assert any(e["original_text"] == "1710034065" for e in body["entities"])
    assert any("op=analyze" in r.message and "result=degraded" in r.message for r in caplog.records)


def test_async_analyze_endpoint_returns_202_and_completes_via_polling(swap_detector):
    """POST /analyze/async returns 202 immediately without holding HTTP open, and GET /analysis delivers final result."""
    sem = MagicMock(spec=IPIIDetector)
    sem.name = "gliner"
    sem.is_ready = True

    def delayed_gliner(blocks):
        time.sleep(0.15)
        return []

    sem.detect_entities.side_effect = delayed_gliner
    swap_detector(CompositePIIDetector(semantic_detector=sem, disambiguator=None))

    api = TestClient(app)
    doc_bytes = _build_docx(["El Sr. Pedro Gómez con cédula 1710034065 firmó el acta."])
    up = api.post(
        "/api/v1/documents",
        files={"file": ("async_doc.docx", doc_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert up.status_code == 201
    job_id = up.json()["job_id"]
    hdr = {"Authorization": f"Bearer {up.json()['access_token']}"}

    start_resp = api.post(f"/api/v1/documents/{job_id}/analyze/async", headers=hdr)
    assert start_resp.status_code == 202
    assert start_resp.json()["status"] == JobStatus.ANALYZING.value

    # Second concurrent start on same job must be rejected with 409 job_busy
    dup_resp = api.post(f"/api/v1/documents/{job_id}/analyze/async", headers=hdr)
    assert dup_resp.status_code == 409

    final_body = None
    for _ in range(40):
        poll = api.get(f"/api/v1/documents/{job_id}/analysis", headers=hdr)
        assert poll.status_code == 200
        body = poll.json()
        if body["status"] != JobStatus.ANALYZING.value:
            final_body = body
            break
        time.sleep(0.05)

    assert final_body is not None
    assert final_body["status"] == JobStatus.ANALYZED.value
    assert final_body["analysis_outcome"] == "complete"
    assert final_body["analysis_stage"] == "completed"
    assert any(e["original_text"] == "1710034065" for e in final_body["entities"])


def test_async_worker_logs_failure_without_exception_details(monkeypatch, caplog):
    use_cases = DocumentUseCases(storage=MagicMock(), detector=MagicMock())
    executor = MagicMock()
    monkeypatch.setattr(use_cases, "_async_executor", executor)
    monkeypatch.setattr(
        use_cases, "_run_analysis_locked", MagicMock(side_effect=RuntimeError("private document text"))
    )
    monkeypatch.setattr(use_cases, "analysis_summary", MagicMock())
    monkeypatch.setattr("anondoc.application.use_cases.job_manager", MagicMock())
    job = MagicMock(status=JobStatus.UPLOADED, job_id="test-job")

    use_cases.start_analysis_async(job)
    worker = executor.submit.call_args.args[0]
    with caplog.at_level(logging.WARNING, logger="anondoc.security"):
        worker()

    assert "event=analysis_background_worker_failed job=test-job error=RuntimeError" in caplog.text
    assert "private document text" not in caplog.text
