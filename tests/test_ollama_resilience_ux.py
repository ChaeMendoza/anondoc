"""
Tests for Ollama Resilience, GLiNER Independence & Resilient UX.

Covers all 13 mandatory offline scenarios without requiring a live Ollama daemon or GLiNER weights:
1. Ollama available + valid response (`deselect`, `analysis_partial=False`, `degraded_engines=[]`).
2. Ollama unavailable at AnonDoc startup (lifespan boots cleanly, logs non-PII fallback, health reports config).
3. Connection error during processing (deterministic + GLiNER preserved, `degraded_engines=["ollama"]`).
4. Ollama timeout during processing.
5. Circuit breaker open fast-fail.
6. Invalid Ollama response (partial & total malformed JSON -> offsets/text/selection intact + controlled degradation).
7. GLiNER continues executing independently when Ollama fails (including exception in `is_available()`).
8. Deterministic detectors continue operating when Ollama fails.
9. Entities detected ONLY by GLiNER are never lost when Ollama fails.
10. Protected entities (`HIGH`, hard deterministic, dual-confirmed, manual) preserve selection.
11. Anti-double-submit in UI + backend concurrency protection (`409 job_busy` in `PATCH /detections` & `POST /analyze`, released in `finally`).
12. UI state recovery after completion/error + non-destructive result recovery via `GET /analysis` without deleting or recreating job (zero PII in `sessionStorage`).
13. Degradation notices distinguish optional Ollama unavailability (`analysis_partial=False`, `COMPLETED`, informational banner) from real GLiNER degradation (`analysis_partial=True`, `PARTIAL`, mandatory ack).
"""
import io
import json
import logging
import re
import shutil
import subprocess  # nosec B404
from pathlib import Path
from typing import List, Optional, Tuple
from unittest.mock import MagicMock

import docx
import pytest
from fastapi.testclient import TestClient

from anondoc.application.dtos import EntityUpdateItemDTO, UpdateDetectionsRequestDTO
from anondoc.application.job_manager import job_manager
from anondoc.application.use_cases import DocumentUseCases, JobBusy
from anondoc.config import AppConfig
from anondoc.domain.entities import (
    DetectionConfidence,
    EntityCategory,
    JobStatus,
    PIIEntity,
)
from anondoc.domain.interfaces import (
    DetectorBusyError,
    IContextualDisambiguator,
    IPIIDetector,
)
from anondoc.infrastructure.detection.composite_detector import CompositePIIDetector
from anondoc.infrastructure.detection.disambiguation_policy import DisambiguationPolicy
from anondoc.infrastructure.detection.ollama_client import (
    OllamaConnectionError,
    OllamaHttpClient,
    OllamaTimeoutError,
)
from anondoc.infrastructure.detection.ollama_disambiguator import (
    OllamaContextualDisambiguator,
)
from anondoc.infrastructure.detection.pii_detector import HybridPIIDetector
from anondoc.main import app
from anondoc.presentation.api import routes

WEB_DIR = Path(__file__).resolve().parent.parent / "anondoc" / "presentation" / "web"


def _extract_candidate(user_msg: str) -> str:
    m = re.search(r"<doc_candidate_[0-9a-f]+>(.*?)</doc_candidate_[0-9a-f]+>", user_msg)
    return m.group(1) if m else ""


def _tags_body(models: List[str]) -> bytes:
    return json.dumps({"models": [{"name": m, "model": m} for m in models]}).encode("utf-8")


def _chat_body(verdict: str, reason_code: str, confidence: float = 0.94) -> bytes:
    content = json.dumps({"verdict": verdict, "reason_code": reason_code, "confidence": confidence})
    return json.dumps({"model": "test-model", "message": {"role": "assistant", "content": content}}).encode("utf-8")


def _build_docx(paragraphs: List[str]) -> bytes:
    doc = docx.Document()
    for p in paragraphs:
        doc.add_paragraph(p)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _fake_gliner(extra_entities: Optional[List[PIIEntity]] = None, *, ready: bool = True, exc: Optional[Exception] = None):
    sem = MagicMock(spec=IPIIDetector)
    sem.name = "gliner"
    sem.is_ready = ready
    if exc is not None:
        sem.detect_entities.side_effect = exc
    else:
        sem.detect_entities.return_value = list(extra_entities or [])
    return sem


@pytest.fixture
def swap_detector():
    orig = routes.use_cases.detector

    def _swap(det):
        routes.use_cases.detector = det

    yield _swap
    routes.use_cases.detector = orig


# =====================================================================
# 1 & 2. Ollama available vs Ollama unavailable at AnonDoc startup
# =====================================================================


def test_scenario_a_ollama_available_and_valid_response(swap_detector):
    def ok_transport(method: str, url: str, body: Optional[bytes], timeout_s: float) -> Tuple[int, bytes]:
        if url.endswith("/api/tags"):
            return 200, _tags_body(["llama3.2:3b"])
        payload = json.loads(body.decode("utf-8"))
        cand = _extract_candidate(payload["messages"][1]["content"])
        if cand == "Empresa Eléctrica Quito":
            return 200, _chat_body("NON_PERSONAL", "institution_or_organization", 0.96)
        return 200, _chat_body("PERSONAL_DATA", "natural_person_name", 0.95)

    client_http = OllamaHttpClient(base_url="http://127.0.0.1:11434", availability_cache_ttl_s=0.0, transport=ok_transport)
    disamb = OllamaContextualDisambiguator(model="llama3.2:3b", client=client_http)
    swap_detector(
        CompositePIIDetector(
            deterministic_detector=HybridPIIDetector(),
            semantic_detector=_fake_gliner([]),
            disambiguator=disamb,
            disambiguation_policy=DisambiguationPolicy(action="deselect"),
        )
    )

    doc_bytes = _build_docx(["Oficio de Empresa Eléctrica Quito para Carlos Alberto Mendoza, cédula 1710034065."])
    with TestClient(app) as client:
        up = client.post(
            "/api/v1/documents",
            files={"file": ("ok.docx", doc_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        ).json()
        hdr = {"Authorization": f"Bearer {up['access_token']}"}
        an = client.post(f"/api/v1/documents/{up['job_id']}/analyze", headers=hdr).json()

        assert an["analysis_partial"] is False
        assert an["partial_reason"] is None
        assert an["active_engines"] == ["deterministic", "gliner", "ollama"]
        assert an["degraded_engines"] == []
        by_text = {e["original_text"]: e for e in an["entities"]}
        assert by_text["Empresa Eléctrica Quito"]["selected"] is False
        assert by_text["Carlos Alberto Mendoza"]["selected"] is True
        assert by_text["1710034065"]["selected"] is True


def test_scenario_b_startup_succeeds_when_ollama_is_down_and_health_reflects_config(
    monkeypatch, swap_detector, caplog
):
    def down_transport(method: str, url: str, body: Optional[bytes], timeout_s: float):
        raise OllamaConnectionError("connection refused at startup")

    client_http = OllamaHttpClient(base_url="http://127.0.0.1:11434", availability_cache_ttl_s=0.0, transport=down_transport)
    disamb = OllamaContextualDisambiguator(model="llama3.2:3b", client=client_http)
    gliner_stub = _fake_gliner([])
    swap_detector(
        CompositePIIDetector(
            deterministic_detector=HybridPIIDetector(),
            semantic_detector=gliner_stub,
            disambiguator=disamb,
            disambiguation_policy=DisambiguationPolicy(action="deselect"),
        )
    )
    monkeypatch.setattr(AppConfig, "ENABLE_OLLAMA", True)
    monkeypatch.setattr(AppConfig, "ENABLE_GLINER", False)

    with caplog.at_level(logging.INFO, logger="anondoc.app"):
        with TestClient(app) as client:
            health = client.get("/api/v1/health").json()
            assert health["status"] == "healthy"
            # Reflects configuration enabled, NOT live Ollama availability
            assert health["ollama_enabled"] is True

            doc_bytes = _build_docx(["Comparece Carlos Alberto Mendoza con cédula 1710034065."])
            up = client.post(
                "/api/v1/documents",
                files={"file": ("startup.docx", doc_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            ).json()
            hdr = {"Authorization": f"Bearer {up['access_token']}"}
            an = client.post(f"/api/v1/documents/{up['job_id']}/analyze", headers=hdr).json()

            assert an["analysis_partial"] is False
            assert an["partial_reason"] is None
            assert an["active_engines"] == ["deterministic", "gliner"]
            assert an["degraded_engines"] == ["ollama"]
            assert gliner_stub.detect_entities.call_count == 1
            assert any(e["original_text"] == "1710034065" and e["selected"] is True for e in an["entities"])

            # End-to-end anonymization completes as COMPLETED (not PARTIAL) when only optional Ollama degraded
            anon = client.post(
                f"/api/v1/documents/{up['job_id']}/anonymize",
                headers=hdr,
                json={"strategy": "REDACTION"},
            ).json()
            assert anon["status"] == JobStatus.COMPLETED.value
            assert anon["analysis_partial"] is False

    assert "startup_ollama_check status=unavailable mode=fallback_active" in caplog.text


# =====================================================================
# 3-10. GLiNER + Deterministic independence under every Ollama failure mode
# =====================================================================


@pytest.mark.parametrize(
    "failure_mode",
    [
        "connection_error",
        "timeout",
        "circuit_open",
        "invalid_json_all",
        "invalid_json_partial",
        "availability_raises",
        "busy",
    ],
)
def test_gliner_and_deterministic_entities_never_lost_on_any_ollama_failure(failure_mode, swap_detector):
    text = "Atención de xavier almeida junto a Empresa Eléctrica Quito y cédula 1710034065."
    gliner_only_text = "xavier almeida"
    gliner_start = text.index(gliner_only_text)
    gliner_ent = PIIEntity(
        category=EntityCategory.PERSON,
        original_text=gliner_only_text,
        start_char=gliner_start,
        end_char=gliner_start + len(gliner_only_text),
        confidence=DetectionConfidence.MEDIUM,
        context=text,
        page_or_section="1",
        block_index=0,
        source_engines=["gliner"],
        validation_details="GLiNER bi-encoder span (score: 0.78)",
    )
    gliner_stub = _fake_gliner([gliner_ent])

    if failure_mode == "availability_raises":
        class BrokenAvailabilityDisambiguator(IContextualDisambiguator):
            @property
            def name(self) -> str:
                return "ollama"

            def is_available(self) -> bool:
                raise RuntimeError("unexpected availability boom")

            def disambiguate_candidates(self, candidates):
                raise AssertionError("should not be called")

        disamb: IContextualDisambiguator = BrokenAvailabilityDisambiguator()
    elif failure_mode == "busy":
        class BusyDisambiguator(IContextualDisambiguator):
            @property
            def name(self) -> str:
                return "ollama"

            def is_available(self) -> bool:
                return True

            def disambiguate_candidates(self, candidates):
                raise DetectorBusyError("busy")

        disamb = BusyDisambiguator()
    else:
        call_counter = {"chat": 0}

        def transport(method: str, url: str, body: Optional[bytes], timeout_s: float) -> Tuple[int, bytes]:
            if url.endswith("/api/tags"):
                return 200, _tags_body(["llama3.2:3b"])
            call_counter["chat"] += 1
            if failure_mode == "connection_error":
                raise OllamaConnectionError("connection reset")
            if failure_mode == "timeout":
                raise OllamaTimeoutError("read timeout")
            if failure_mode == "invalid_json_all":
                return 200, b"{malformed-not-json"
            if failure_mode == "invalid_json_partial":
                # First candidate fails with invalid JSON, second succeeds
                if call_counter["chat"] == 1:
                    return 200, b"{broken-first-candidate"
                return 200, _chat_body("PERSONAL_DATA", "natural_person_name", 0.92)
            raise OllamaConnectionError("down")

        client_http = OllamaHttpClient(
            base_url="http://127.0.0.1:11434",
            availability_cache_ttl_s=0.0,
            circuit_failure_threshold=1,
            circuit_cooldown_s=60.0,
            transport=transport,
        )
        if failure_mode == "circuit_open":
            # Force circuit breaker open before running detection
            client_http._record_failure()
            assert client_http.is_circuit_open is True
        disamb = OllamaContextualDisambiguator(model="llama3.2:3b", client=client_http)

    comp = CompositePIIDetector(
        deterministic_detector=HybridPIIDetector(),
        semantic_detector=gliner_stub,
        disambiguator=disamb,
        disambiguation_policy=DisambiguationPolicy(action="deselect"),
    )
    swap_detector(comp)

    doc_bytes = _build_docx([text])
    with TestClient(app) as client:
        up = client.post(
            "/api/v1/documents",
            files={"file": (f"{failure_mode}.docx", doc_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        ).json()
        hdr = {"Authorization": f"Bearer {up['access_token']}"}
        an = client.post(f"/api/v1/documents/{up['job_id']}/analyze", headers=hdr).json()

    # GLiNER ran independently of Ollama
    assert gliner_stub.detect_entities.call_count == 1
    # API reports non-partial because deterministic + GLiNER both succeeded; Ollama recorded as degraded
    assert an["analysis_partial"] is False
    assert an["partial_reason"] is None
    assert "deterministic" in an["active_engines"]
    assert "gliner" in an["active_engines"]
    assert an["degraded_engines"] == ["ollama"]
    assert any("DESAMBIGUACIÓN CONTEXTUAL NO DISPONIBLE" in lim for lim in an["limitations"])
    assert not any(lim.startswith("ANÁLISIS PARCIAL") for lim in an["limitations"])

    by_text = {e["original_text"]: e for e in an["entities"]}
    # GLiNER-only entity preserved intact and selected
    assert gliner_only_text in by_text
    assert by_text[gliner_only_text]["category"] == "PERSON"
    assert by_text[gliner_only_text]["selected"] is True
    # Deterministic hard protected entity preserved intact and selected
    assert "1710034065" in by_text
    assert by_text["1710034065"]["selected"] is True
    # Deterministic soft entity preserved intact and selected (not falsely dropped on Ollama failure)
    assert "Empresa Eléctrica Quito" in by_text
    assert by_text["Empresa Eléctrica Quito"]["selected"] is True


def test_gliner_unavailable_still_triggers_partial_warning_independently_of_ollama(swap_detector):
    """When GLiNER is unavailable (Scenario E), analysis_partial MUST remain True even if Ollama works."""
    def ok_transport(method: str, url: str, body: Optional[bytes], timeout_s: float) -> Tuple[int, bytes]:
        if url.endswith("/api/tags"):
            return 200, _tags_body(["llama3.2:3b"])
        return 200, _chat_body("PERSONAL_DATA", "natural_person_name", 0.9)

    client_http = OllamaHttpClient(base_url="http://127.0.0.1:11434", availability_cache_ttl_s=0.0, transport=ok_transport)
    disamb = OllamaContextualDisambiguator(model="llama3.2:3b", client=client_http)
    swap_detector(
        CompositePIIDetector(
            deterministic_detector=HybridPIIDetector(),
            semantic_detector=_fake_gliner(ready=False),
            disambiguator=disamb,
            disambiguation_policy=DisambiguationPolicy(action="deselect"),
        )
    )

    doc_bytes = _build_docx(["Comparece Carlos Alberto Mendoza con cédula 1710034065."])
    with TestClient(app) as client:
        up = client.post(
            "/api/v1/documents",
            files={"file": ("no_gliner.docx", doc_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        ).json()
        hdr = {"Authorization": f"Bearer {up['access_token']}"}
        an = client.post(f"/api/v1/documents/{up['job_id']}/analyze", headers=hdr).json()

    assert an["analysis_partial"] is True
    assert an["partial_reason"] == "unavailable"
    assert an["active_engines"] == ["deterministic", "ollama"]
    assert an["degraded_engines"] == ["gliner"]
    assert any(lim.startswith("ANÁLISIS PARCIAL") for lim in an["limitations"])


# =====================================================================
# 11. Backend concurrency protection (update_detections + analyze)
# =====================================================================


def test_backend_update_detections_enforces_job_lock_and_releases_on_exception():
    uc = DocumentUseCases(detector=HybridPIIDetector())
    doc_bytes = _build_docx(["Comparece Carlos Alberto Mendoza con cédula 1710034065."])
    up = uc.upload_document("lock_test.docx", doc_bytes)
    job = job_manager.get_authorized_job(up.job_id, up.access_token)
    assert job is not None
    uc.analyze_document(job)

    req = UpdateDetectionsRequestDTO(
        entities=[
            EntityUpdateItemDTO(
                id=job.entities[0].id,
                category=job.entities[0].category,
                original_text=job.entities[0].original_text,
                selected=True,
            )
        ]
    )

    # Simulate an active operation on the same job -> PATCH MUST reject with JobBusy (HTTP 409)
    assert job_manager.begin_operation(job) is True
    try:
        with pytest.raises(JobBusy):
            uc.update_detections(job, req)
    finally:
        job_manager.end_operation(job)

    # Force an exception inside update_detections and confirm finally releases job.busy!
    orig_update = job_manager.update_job
    try:
        job_manager.update_job = MagicMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError, match="boom"):
            uc.update_detections(job, req)
    finally:
        job_manager.update_job = orig_update

    assert job.busy is False
    # Subsequent update succeeds immediately without deadlock
    updated = uc.update_detections(job, req)
    assert updated.total_entities == 1
    uc.delete_job(job)


def test_api_returns_409_job_busy_on_concurrent_patch_during_active_operation(swap_detector):
    swap_detector(HybridPIIDetector())
    doc_bytes = _build_docx(["Cédula 1710034065."])
    with TestClient(app) as client:
        up = client.post(
            "/api/v1/documents",
            files={"file": ("busy_patch.docx", doc_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        ).json()
        hdr = {"Authorization": f"Bearer {up['access_token']}"}
        an = client.post(f"/api/v1/documents/{up['job_id']}/analyze", headers=hdr).json()

        job = job_manager.get_authorized_job(up["job_id"], up["access_token"])
        assert job is not None
        assert job_manager.begin_operation(job) is True
        try:
            r_patch = client.patch(
                f"/api/v1/documents/{up['job_id']}/detections",
                headers=hdr,
                json={"entities": an["entities"]},
            )
            assert r_patch.status_code == 409
            assert r_patch.json()["code"] == "job_busy"

            r_reanalyze = client.post(f"/api/v1/documents/{up['job_id']}/analyze", headers=hdr)
            assert r_reanalyze.status_code == 409
            assert r_reanalyze.json()["code"] == "job_busy"
        finally:
            job_manager.end_operation(job)


# =====================================================================
# 12 & 13. Frontend UX behavior: double-submit lock, recovery & banners
# =====================================================================


def test_frontend_static_resilience_contracts():
    js = (WEB_DIR / "static" / "app.js").read_text(encoding="utf-8")
    html = (WEB_DIR / "templates" / "index.html").read_text(encoding="utf-8")

    # Recovery without DELETE and without storing PII in sessionStorage
    assert "recoverExistingAnalysis" in js
    assert "PENDING_JOB_STORAGE_KEY" in js
    assert 'id="recoveryBox"' in html
    assert 'id="btnRecoverResult"' in html
    # Distinct banners for Ollama optional degradation vs GLiNER partial analysis
    assert 'id="ollamaDegradedBanner"' in html
    assert 'id="reviewProgress"' in html
    assert 'id="progressElapsed"' in html
    # Honest elapsed timer (seconds/minutes) without fake progress percentage labels
    elapsed_block = js.split("function formatElapsed")[1].split("function startElapsedTimer")[0]
    assert "Tiempo transcurrido:" in elapsed_block
    assert "100%" not in elapsed_block


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js no disponible para pruebas comportamentales JS.")
def test_frontend_js_double_submit_lock_recovery_and_degradation_banners():
    """Executes real app.js inside a lightweight Node.js VM DOM harness (0 external deps)."""
    app_js_path = str(WEB_DIR / "static" / "app.js")
    harness = r"""
const fs = require("fs");
const vm = require("vm");

function makeEl(id = "") {
  const listeners = {};
  const classes = new Set();
  return {
    id,
    hidden: false,
    disabled: false,
    checked: false,
    indeterminate: false,
    value: "",
    textContent: "",
    innerHTML: "",
    title: "",
    accept: "",
    dataset: {},
    children: [],
    classList: {
      add(c) { classes.add(c); },
      remove(c) { classes.delete(c); },
      toggle(c, f) { if (f) classes.add(c); else classes.delete(c); },
      contains(c) { return classes.has(c); },
    },
    addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
    dispatch(ev, payload = {}) {
      for (const fn of listeners[ev] || []) fn(payload);
    },
    setAttribute() {},
    appendChild(child) { this.children.push(child); return child; },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    querySelector() { return makeEl(); },
    querySelectorAll() { return []; },
    focus() {},
    click() { this.dispatch("click"); },
    remove() {},
  };
}

const elements = {};
const ids = [
  "uploadSection", "reviewSection", "resultSection", "dropZone", "fileInput",
  "uploadProgress", "progressText", "progressElapsed", "progressHint",
  "recoveryBox", "recoveryMessage", "btnRecoverResult", "btnDiscardRecovery",
  "uploadError", "fileCard", "fileName", "fileFormat", "fileSize", "btnStart",
  "btnClearFile", "reviewProgress", "reviewProgressText", "reviewProgressElapsed",
  "partialBanner", "partialMessage", "ollamaDegradedBanner", "ollamaDegradedMessage",
  "btnReanalyze", "visualRedactionBanner", "visualRedactionMessage",
  "visualReadyBanner", "visualReadyMessage", "ocrSummaryPanel", "ocrSummaryChips",
  "ocrPagesList", "limitationsBox", "limitationsList", "reviewError",
  "categorySummary", "partialAckRow", "partialAck", "resIcon", "resTitle",
  "resLead", "resPartial", "resError", "docTitle", "docMeta", "chipTotal",
  "chipHigh", "chipMed", "chipLow", "masterCheckbox", "entitiesTableBody",
  "categoryFilter", "confidenceFilter", "btnSelectAll", "btnDeselectAll",
  "btnAddManual", "manualCardHint", "manualText", "manualCategory",
  "btnExecuteAnonymization", "customPlaceholder", "btnBackToUpload", "btnReset",
  "btnDownload", "resStrategy", "resMode", "resCount", "resVerification",
  "resWarnings", "maxSize", "allowedFormats"
];
for (const id of ids) elements[id] = makeEl(id);

const storageMap = new Map();
const sessionStorage = {
  getItem(k) { return storageMap.has(k) ? storageMap.get(k) : null; },
  setItem(k, v) { storageMap.set(k, String(v)); },
  removeItem(k) { storageMap.delete(k); },
};

const fetchCalls = [];
let mode = "double_click";
let resolveAnalyze = null;

async function mockFetch(url, opts = {}) {
  const method = (opts.method || "GET").toUpperCase();
  fetchCalls.push({ method, url });
  if (url === "/api/v1/health") {
    return {
      ok: true,
      status: 200,
      json: async () => ({
        max_file_size_bytes: 26214400,
        allowed_extensions: [".pdf", ".docx"],
        semantic_engine_enabled: false,
        ollama_enabled: true,
      }),
    };
  }
  if (method === "POST" && url === "/api/v1/documents") {
    return {
      ok: true,
      status: 201,
      json: async () => ({
        job_id: "job_abc123",
        access_token: "tok_xyz789",
        filename: "contrato.docx",
        format: "docx",
      }),
    };
  }
  if (method === "POST" && url.endsWith("/analyze")) {
    if (mode === "network_drop") {
      throw new TypeError("Failed to fetch");
    }
    return await new Promise((resolve) => {
      resolveAnalyze = () => resolve({
        ok: true,
        status: 200,
        json: async () => ({
          job_id: "job_abc123",
          status: "ANALYZED",
          entities: [
            { id: "e1", category: "PERSON", original_text: "Carlos Mendoza", confidence: "HIGH", context: "ctx", page_or_section: "1", selected: true }
          ],
          categories_found: ["PERSON"],
          analysis_partial: false,
          partial_reason: null,
          active_engines: ["deterministic", "gliner"],
          degraded_engines: ["ollama"],
          limitations: ["DESAMBIGUACIÓN CONTEXTUAL NO DISPONIBLE: Ollama no estuvo disponible."],
        }),
      });
    });
  }
  if (method === "GET" && url.endsWith("/analysis")) {
    return {
      ok: true,
      status: 200,
      json: async () => ({
        job_id: "job_abc123",
        status: "ANALYZED",
        entities: [
          { id: "e1", category: "PERSON", original_text: "Ana Ruiz", confidence: "HIGH", context: "ctx", page_or_section: "1", selected: true }
        ],
        categories_found: ["PERSON"],
        analysis_partial: false,
        partial_reason: null,
        active_engines: ["deterministic"],
        degraded_engines: ["ollama"],
        limitations: [],
      }),
    };
  }
  return { ok: true, status: 204, json: async () => ({}) };
}

class MockFormData { append() {} }
const document = {
  getElementById(id) { return elements[id] || makeEl(id); },
  createElement(tag) { return makeEl(tag); },
  querySelector() { return makeEl(); },
  body: makeEl("body"),
};

const ctx = vm.createContext({
  console,
  document,
  sessionStorage,
  fetch: mockFetch,
  FormData: MockFormData,
  setInterval,
  clearInterval,
  setTimeout,
  clearTimeout,
  confirm: () => true,
  URL: { createObjectURL: () => "blob:x", revokeObjectURL() {} },
});

const code = fs.readFileSync(process.argv[1], "utf8");
vm.runInContext(code + "\nglobalThis.__state = state;", ctx);
const appState = ctx.__state;

(async () => {
  // Wait for initial loadLimits()
  await new Promise(r => setTimeout(r, 20));
  if (!appState.ollamaEnabled) throw new Error("ollamaEnabled should be true from /health");

  // 1. Test double-click prevention & busy control restoration
  appState.selectedFile = { name: "contrato.docx", size: 1024 };
  const p1 = ctx.startAnalysis();
  const p2 = ctx.startAnalysis(); // immediate double-click MUST be ignored!
  await new Promise(r => setTimeout(r, 20));

  if (!elements.btnStart.disabled) throw new Error("btnStart must be disabled while busy");
  if (!elements.btnSelectAll.disabled) throw new Error("btnSelectAll must be disabled while busy");
  const uploads = fetchCalls.filter(c => c.method === "POST" && c.url === "/api/v1/documents");
  if (uploads.length !== 1) throw new Error("Expected exactly 1 upload, got " + uploads.length);

  // Verify sessionStorage contains ONLY ephemeral job reference, zero document text
  const saved = sessionStorage.getItem("anondoc_pending_job");
  if (!saved || !saved.includes("job_abc123") || saved.includes("Carlos")) {
    throw new Error("Invalid sessionStorage content: " + saved);
  }

  resolveAnalyze();
  await Promise.all([p1, p2]);

  // Controls recovered after completion
  if (elements.btnStart.disabled) throw new Error("btnStart must recover after completion");
  if (appState.busy) throw new Error("state.busy must be false after completion");
  if (sessionStorage.getItem("anondoc_pending_job") !== null) {
    throw new Error("sessionStorage must clear once analysis result is rendered");
  }

  // Ollama-only degradation: informational banner visible, partialBanner & partialAckRow HIDDEN
  if (elements.ollamaDegradedBanner.hidden !== false) {
    throw new Error("ollamaDegradedBanner must be visible when ollama is in degraded_engines");
  }
  if (elements.partialBanner.hidden !== true || elements.partialAckRow.hidden !== true) {
    throw new Error("partialBanner and partialAckRow must stay hidden when analysis_partial is false");
  }

  // 2. Test GLiNER partial degradation shows partialBanner & partialAckRow
  ctx.renderReviewView({
    entities: [],
    categories_found: [],
    analysis_partial: true,
    partial_reason: "unavailable",
    active_engines: ["deterministic"],
    degraded_engines: ["gliner"],
    limitations: [],
  });
  if (elements.partialBanner.hidden !== false || elements.partialAckRow.hidden !== false) {
    throw new Error("partialBanner and partialAckRow must be visible when GLiNER degraded");
  }
  if (elements.ollamaDegradedBanner.hidden !== true) {
    throw new Error("ollamaDegradedBanner must be hidden when only GLiNER degraded");
  }

  // 3. Test network drop during /analyze recovers via GET /analysis WITHOUT calling DELETE
  fetchCalls.length = 0;
  mode = "network_drop";
  appState.currentJobId = null;
  appState.accessToken = null;
  appState.selectedFile = { name: "contrato.docx", size: 1024 };
  await ctx.startAnalysis();

  const deletes = fetchCalls.filter(c => c.method === "DELETE");
  const gets = fetchCalls.filter(c => c.method === "GET" && c.url.endsWith("/analysis"));
  if (deletes.length !== 0) throw new Error("Must NOT delete server job on network drop during analyze");
  if (gets.length < 1) throw new Error("Must query GET /analysis to recover existing result");
  if (appState.entities.length !== 1 || appState.entities[0].original_text !== "Ana Ruiz") {
    throw new Error("Failed to recover completed entities from GET /analysis");
  }
  if (appState.busy || elements.btnStart.disabled) {
    throw new Error("Controls must recover cleanly after recovery flow");
  }

  console.log("JS_HARNESS_OK");
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(  # nosec B603 B607
        ["node", "-e", harness, app_js_path],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"JS harness failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    assert "JS_HARNESS_OK" in proc.stdout
