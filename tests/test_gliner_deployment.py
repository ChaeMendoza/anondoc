"""
Unit tests for GLiNER configuration, explicit availability states, offline cache
validation, model preparation workflow, and truthful health reporting.
These tests run without real model weights and do not claim real model execution.
"""
import importlib.util
import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from anondoc.application.use_cases import DocumentUseCases
from anondoc.config import (
    AppConfig,
    DEFAULT_GLINER_MODEL,
    DEFAULT_GLINER_MODEL_REVISION,
)
from anondoc.domain.interfaces import DetectorInferenceError
from anondoc.infrastructure.detection import gliner_detector as gd_mod
from anondoc.infrastructure.detection import gliner_model_prep as prep_mod
from anondoc.infrastructure.detection.composite_detector import CompositePIIDetector
from anondoc.infrastructure.detection.gliner_detector import (
    GLiNERAvailabilityStatus,
    GLiNERDetector,
    describe_gliner_availability,
)


@pytest.fixture(autouse=True)
def _restore_config():
    try:
        yield
    finally:
        AppConfig.reload()


def _create_fake_model_dir(base: Path, *, backbone: str = "", corrupted_json: bool = False, empty_weights: bool = False) -> Path:
    model_dir = base / "gliner_model"
    model_dir.mkdir(parents=True, exist_ok=True)
    if corrupted_json:
        (model_dir / "gliner_config.json").write_text("{invalid json", encoding="utf-8")
    else:
        cfg = {"max_len": 384}
        if backbone:
            cfg["model_name"] = backbone
        (model_dir / "gliner_config.json").write_text(json.dumps(cfg), encoding="utf-8")
    if empty_weights:
        (model_dir / "model.safetensors").write_bytes(b"")
    else:
        (model_dir / "model.safetensors").write_bytes(b"FAKE_SAFETENSORS_BYTES")
    return model_dir


def _create_fake_backbone_dir(base: Path, *, include_tokenizer: bool = True) -> Path:
    bb_dir = base / "backbone"
    bb_dir.mkdir(parents=True, exist_ok=True)
    (bb_dir / "config.json").write_text(json.dumps({"model_type": "deberta-v2"}), encoding="utf-8")
    if include_tokenizer:
        (bb_dir / "spm.model").write_bytes(b"FAKE_SPM_TOKENIZER")
    return bb_dir


# =====================================================================
# 1. GLiNER Configuration in AppConfig
# =====================================================================


def test_gliner_config_defaults_and_custom_model_revision():
    AppConfig.reload({})
    assert AppConfig.ENABLE_GLINER is False
    assert AppConfig.GLINER_MODEL == DEFAULT_GLINER_MODEL
    assert AppConfig.GLINER_MODEL_REVISION == DEFAULT_GLINER_MODEL_REVISION
    assert AppConfig.GLINER_TIMEOUT_SECONDS == 180.0

    # Custom model without explicit revision does not inherit default model's commit SHA
    AppConfig.reload({
        "ANONDOC_ENABLE_GLINER": "true",
        "ANONDOC_GLINER_MODEL": "urchade/gliner_small-v2.1",
    })
    assert AppConfig.ENABLE_GLINER is True
    assert AppConfig.GLINER_MODEL == "urchade/gliner_small-v2.1"
    assert AppConfig.GLINER_MODEL_REVISION == ""

    # Explicit revision overrides default
    AppConfig.reload({
        "ANONDOC_GLINER_MODEL": "urchade/gliner_small-v2.1",
        "ANONDOC_GLINER_MODEL_REVISION": "deadbeef1234",
    })
    assert AppConfig.GLINER_MODEL_REVISION == "deadbeef1234"

    # Invalid model / revision containing traversal or whitespace falls back safely
    AppConfig.reload({
        "ANONDOC_GLINER_MODEL": "../etc/passwd",
        "ANONDOC_GLINER_MODEL_REVISION": "bad rev\n",
    })
    assert AppConfig.GLINER_MODEL == DEFAULT_GLINER_MODEL
    assert AppConfig.GLINER_MODEL_REVISION == DEFAULT_GLINER_MODEL_REVISION


# =====================================================================
# 2. Explicit GLiNER Availability States & Strict Offline Loading
# =====================================================================


def test_gliner_status_disabled_by_config():
    AppConfig.reload({"ANONDOC_ENABLE_GLINER": "false"})
    report = describe_gliner_availability()
    assert report["status"] == GLiNERAvailabilityStatus.DISABLED.value
    assert report["is_ready"] is False


def test_gliner_status_package_missing(monkeypatch):
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None if name == "gliner" else object())
    det = GLiNERDetector()
    try:
        assert det.is_ready is False
        assert det.availability_status == GLiNERAvailabilityStatus.PACKAGE_MISSING
        assert det.status_report()["status"] == "package_missing"
    finally:
        det.close()


def test_gliner_status_weights_missing_never_downloads(monkeypatch, tmp_path):
    called_from_pretrained = {"called": False}

    fake_gliner_mod = types.ModuleType("gliner")

    class _FakeGLiNER:
        @staticmethod
        def from_pretrained(*args, **kwargs):
            called_from_pretrained["called"] = True
            raise AssertionError("No debe invocar from_pretrained si la caché local está ausente")

    fake_gliner_mod.GLiNER = _FakeGLiNER
    monkeypatch.setitem(sys.modules, "gliner", fake_gliner_mod)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf_empty"))
    monkeypatch.setattr(
        gd_mod,
        "check_cached_gliner_artifacts",
        lambda model_id, revision=None: (False, "cache_missing", None, None),
    )

    det = GLiNERDetector(local_files_only=True)
    try:
        assert det.is_ready is False
        assert det.availability_status == GLiNERAvailabilityStatus.WEIGHTS_MISSING
        assert called_from_pretrained["called"] is False
    finally:
        det.close()


def test_gliner_status_corrupted_or_incompatible(monkeypatch, tmp_path):
    fake_gliner_mod = types.ModuleType("gliner")

    class _BrokenGLiNER:
        @staticmethod
        def from_pretrained(*args, **kwargs):
            raise RuntimeError("corrupted tensor header")

    fake_gliner_mod.GLiNER = _BrokenGLiNER
    monkeypatch.setitem(sys.modules, "gliner", fake_gliner_mod)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf"))

    model_dir = _create_fake_model_dir(tmp_path)
    monkeypatch.setattr(
        gd_mod,
        "check_cached_gliner_artifacts",
        lambda model_id, revision=None: (True, "ok", model_dir, None),
    )

    det = GLiNERDetector(model_name=str(model_dir), local_files_only=True)
    try:
        assert det.is_ready is False
        assert det.availability_status == GLiNERAvailabilityStatus.MODEL_CORRUPTED_OR_INCOMPATIBLE
    finally:
        det.close()


def test_gliner_loads_strictly_offline_and_tracks_inference_error_state(monkeypatch, tmp_path):
    captured = {}

    class _MockModel:
        def __init__(self):
            self.device = None
            self.eval_called = False
            self.fail_next = False

        def to(self, device):
            self.device = device
            return self

        def eval(self):
            self.eval_called = True
            return self

        def predict_entities(self, text, labels, threshold=0.5, flat_ner=True):
            if self.fail_next:
                raise RuntimeError("synthetic inference failure")
            return []

    mock_model = _MockModel()
    fake_gliner_mod = types.ModuleType("gliner")

    class _FakeGLiNER:
        @staticmethod
        def from_pretrained(model_path, local_files_only=False, map_location=None):
            captured["model_path"] = model_path
            captured["local_files_only"] = local_files_only
            captured["map_location"] = map_location
            captured["hf_offline_env"] = gd_mod.os.environ.get("HF_HUB_OFFLINE")
            return mock_model

    fake_gliner_mod.GLiNER = _FakeGLiNER
    monkeypatch.setitem(sys.modules, "gliner", fake_gliner_mod)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf"))

    model_dir = _create_fake_model_dir(tmp_path)
    det = GLiNERDetector(model_name=str(model_dir), device="cpu", local_files_only=True)
    try:
        assert det.is_ready is True
        assert det.availability_status == GLiNERAvailabilityStatus.READY
        assert captured["model_path"] == str(model_dir)
        assert captured["local_files_only"] is True
        assert captured["map_location"] == "cpu"
        assert captured["hf_offline_env"] == "1"
        assert mock_model.device == "cpu"
        assert mock_model.eval_called is True

        # Inference error is reflected explicitly
        mock_model.fail_next = True
        with pytest.raises(DetectorInferenceError):
            det.detect_entities([{"text": "Texto de prueba", "page_or_section": "1"}])
        assert det.availability_status == GLiNERAvailabilityStatus.INFERENCE_ERROR

        # Subsequent successful inference clears error status back to READY
        mock_model.fail_next = False
        assert det.detect_entities([{"text": "Texto de prueba", "page_or_section": "1"}]) == []
        assert det.availability_status == GLiNERAvailabilityStatus.READY
    finally:
        det.close()


# =====================================================================
# 3. Truthful Health Reporting (never claims active when unavailable)
# =====================================================================


def test_health_check_reports_real_gliner_availability(monkeypatch):
    # Enabled in config, but semantic detector not ready -> health reports False
    AppConfig.reload({"ANONDOC_ENABLE_GLINER": "true"})
    unready_sem = MagicMock()
    unready_sem.is_ready = False
    uc = DocumentUseCases(detector=CompositePIIDetector(semantic_detector=unready_sem))
    assert uc.health_check().semantic_engine_enabled is False

    # Enabled in config AND semantic detector actually loaded -> health reports True
    ready_sem = MagicMock()
    ready_sem.is_ready = True
    uc_ready = DocumentUseCases(detector=CompositePIIDetector(semantic_detector=ready_sem))
    assert uc_ready.health_check().semantic_engine_enabled is True

    # Disabled in config -> health reports False even if detector stub were ready
    AppConfig.reload({"ANONDOC_ENABLE_GLINER": "false"})
    assert uc_ready.health_check().semantic_engine_enabled is False


# =====================================================================
# 4. Cache Validation & Model Preparation Workflow (without real download)
# =====================================================================


def test_cache_validation_rejects_empty_dir_zero_byte_weights_and_corrupted_json(tmp_path):
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    ok, detail, _ = prep_mod.validate_local_model_dir(empty_dir)
    assert ok is False and detail == "gliner_config_missing"

    zero_dir = _create_fake_model_dir(tmp_path / "zero", empty_weights=True)
    ok, detail, _ = prep_mod.validate_local_model_dir(zero_dir)
    assert ok is False and detail == "weights_file_missing"

    bad_json_dir = _create_fake_model_dir(tmp_path / "bad_json", corrupted_json=True)
    ok, detail, _ = prep_mod.validate_local_model_dir(bad_json_dir)
    assert ok is False and detail == "gliner_config_corrupted"

    bb_missing_tok = _create_fake_backbone_dir(tmp_path / "bb_no_tok", include_tokenizer=False)
    ok_bb, detail_bb = prep_mod.validate_local_backbone_dir(bb_missing_tok)
    assert ok_bb is False and detail_bb == "backbone_tokenizer_missing"

    bb_ok = _create_fake_backbone_dir(tmp_path / "bb_ok", include_tokenizer=True)
    ok_bb, detail_bb = prep_mod.validate_local_backbone_dir(bb_ok)
    assert ok_bb is True and detail_bb == "ok"


def test_prepare_gliner_model_skips_when_disabled(monkeypatch, tmp_path):
    AppConfig.reload({"ANONDOC_ENABLE_GLINER": "false"})
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf"))
    assert prep_mod.prepare_gliner_model() == 0
    assert not (tmp_path / "hf").exists()


def test_prepare_gliner_model_skips_redownload_when_cached_and_verified(monkeypatch, tmp_path):
    AppConfig.reload({"ANONDOC_ENABLE_GLINER": "true"})
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf"))

    fake_gliner_mod = types.ModuleType("gliner")
    monkeypatch.setitem(sys.modules, "gliner", fake_gliner_mod)

    download_called = {"count": 0}
    fake_hf_mod = types.ModuleType("huggingface_hub")

    def _fail_download(*args, **kwargs):
        download_called["count"] += 1
        raise AssertionError("No debe volver a descargar cuando la caché ya está completa")

    fake_hf_mod.snapshot_download = _fail_download
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf_mod)

    model_dir = _create_fake_model_dir(tmp_path, backbone="microsoft/mdeberta-v3-base")
    monkeypatch.setattr(
        prep_mod,
        "check_cached_gliner_artifacts",
        lambda model_id, revision=None: (True, "ok", model_dir, "microsoft/mdeberta-v3-base"),
    )
    monkeypatch.setattr(prep_mod, "verify_offline_load", lambda d, device="cpu": (True, "ok"))

    assert prep_mod.prepare_gliner_model() == 0
    assert download_called["count"] == 0
    marker = prep_mod.get_ready_marker_path()
    assert marker.is_file()
    marker_data = json.loads(marker.read_text(encoding="utf-8"))
    assert marker_data["verified_offline"] is True
    assert not prep_mod.get_init_lock_path().exists()


def test_prepare_gliner_model_downloads_model_and_backbone_when_missing(monkeypatch, tmp_path):
    AppConfig.reload({"ANONDOC_ENABLE_GLINER": "true"})
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf"))

    fake_gliner_mod = types.ModuleType("gliner")
    monkeypatch.setitem(sys.modules, "gliner", fake_gliner_mod)

    model_dir = _create_fake_model_dir(tmp_path, backbone="microsoft/mdeberta-v3-base")
    bb_dir = _create_fake_backbone_dir(tmp_path, include_tokenizer=True)

    downloads = []
    fake_hf_mod = types.ModuleType("huggingface_hub")

    def _fake_snapshot_download(repo_id, revision=None, local_files_only=False, **kwargs):
        if local_files_only:
            if repo_id == DEFAULT_GLINER_MODEL and DEFAULT_GLINER_MODEL in downloads:
                return str(model_dir)
            if repo_id == "microsoft/mdeberta-v3-base" and "microsoft/mdeberta-v3-base" in downloads:
                return str(bb_dir)
            raise FileNotFoundError("not cached yet")
        downloads.append(repo_id)
        return str(model_dir if repo_id == DEFAULT_GLINER_MODEL else bb_dir)

    fake_hf_mod.snapshot_download = _fake_snapshot_download
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf_mod)
    monkeypatch.setattr(prep_mod, "_select_model_ignore_patterns", lambda m, r: ["pytorch_model.bin"])
    monkeypatch.setattr(prep_mod, "verify_offline_load", lambda d, device="cpu": (True, "ok"))

    assert prep_mod.prepare_gliner_model() == 0
    assert downloads == [DEFAULT_GLINER_MODEL, "microsoft/mdeberta-v3-base"]
    assert prep_mod.get_ready_marker_path().is_file()
    assert not prep_mod.get_init_lock_path().exists()


def test_prepare_gliner_model_returns_error_on_download_failure(monkeypatch, tmp_path):
    AppConfig.reload({"ANONDOC_ENABLE_GLINER": "true"})
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf"))

    fake_gliner_mod = types.ModuleType("gliner")
    monkeypatch.setitem(sys.modules, "gliner", fake_gliner_mod)

    fake_hf_mod = types.ModuleType("huggingface_hub")

    def _broken_download(*args, **kwargs):
        raise RuntimeError("network unreachable")

    fake_hf_mod.snapshot_download = _broken_download
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf_mod)

    assert prep_mod.prepare_gliner_model() == 1
    assert not prep_mod.get_ready_marker_path().exists()
    assert not prep_mod.get_init_lock_path().exists()


def test_wait_for_init_lock_handles_absent_and_stale_locks(monkeypatch, tmp_path):
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf"))
    assert prep_mod.wait_for_init_lock(timeout_seconds=0.1, poll_interval=0.05) is True

    lock = prep_mod.get_init_lock_path()
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("{}", encoding="utf-8")
    # Fresh lock times out cleanly when bounded
    assert prep_mod.wait_for_init_lock(timeout_seconds=0.05, poll_interval=0.02) is False
    # Stale lock is ignored cleanly
    monkeypatch.setattr(prep_mod, "STALE_LOCK_SECONDS", -1.0)
    assert prep_mod.wait_for_init_lock(timeout_seconds=0.1, poll_interval=0.02) is True


def test_direct_hf_cache_resolution_accepts_minimal_snapshot_layout(monkeypatch, tmp_path):
    """
    Verifies offline resolution against standard HF hub cache layout when optional
    repo files (.gitattributes, README.md, pytorch_model.bin) were intentionally omitted.
    """
    hf_home = tmp_path / "hf"
    hub = hf_home / "hub"
    monkeypatch.setenv("HF_HOME", str(hf_home))
    monkeypatch.setenv("HF_HUB_CACHE", str(hub))

    model_snap = hub / "models--urchade--gliner_multi-v2.1" / "snapshots" / DEFAULT_GLINER_MODEL_REVISION
    model_snap.mkdir(parents=True)
    (model_snap / "gliner_config.json").write_text(
        json.dumps({"model_name": "microsoft/mdeberta-v3-base"}), encoding="utf-8"
    )
    (model_snap / "model.safetensors").write_bytes(b"WEIGHTS")

    bb_rev = prep_mod.KNOWN_BACKBONE_REVISIONS["microsoft/mdeberta-v3-base"]
    bb_snap = hub / "models--microsoft--mdeberta-v3-base" / "snapshots" / bb_rev
    bb_snap.mkdir(parents=True)
    (bb_snap / "config.json").write_text(json.dumps({"model_type": "deberta-v2"}), encoding="utf-8")
    (bb_snap / "spm.model").write_bytes(b"TOKENIZER")

    ok, detail, resolved_dir, backbone = prep_mod.check_cached_gliner_artifacts(
        DEFAULT_GLINER_MODEL, revision=DEFAULT_GLINER_MODEL_REVISION
    )
    assert ok is True
    assert detail == "ok"
    assert resolved_dir == model_snap
    assert backbone == "microsoft/mdeberta-v3-base"
