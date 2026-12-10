"""
Tests for centralized `.env` / environment configuration, validation, legacy compatibility,
Podman/Docker host connectivity guardrails, detector initialization, and Compose structure.
"""
import logging
from pathlib import Path
from typing import Dict

import pytest
import yaml

from anondoc.config import (
    AppConfig,
    _env_bool,
    _env_choice,
    _env_float,
    _env_float_clamped,
    _env_int,
    _env_int_clamped,
)
from anondoc.infrastructure.detection.composite_detector import CompositePIIDetector
from anondoc.infrastructure.detection.factory import build_detector
from anondoc.infrastructure.detection.gliner_detector import GLiNERDetector
from anondoc.infrastructure.detection.ollama_client import (
    OllamaSecurityError,
    validate_ollama_base_url,
)
from anondoc.infrastructure.detection.pii_detector import HybridPIIDetector

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _restore_app_config():
    """Ensure AppConfig is restored from the process environment after every test."""
    try:
        yield
    finally:
        AppConfig.reload()


def _parse_dotenv_file(path: Path) -> Dict[str, str]:
    entries: Dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        assert "=" in line, f"Línea mal formada en {path.name}: {raw_line!r}"
        key, value = line.split("=", 1)
        key = key.strip()
        assert key not in entries, f"Variable duplicada en {path.name}: {key}"
        entries[key] = value.strip()
    return entries


# =====================================================================
# 1. Safe defaults & clean environment (including missing .env)
# =====================================================================


def test_safe_defaults_with_empty_environment_and_no_dotenv():
    """Even when .env is absent and no ANONDOC_* env vars are set, safe defaults apply."""
    AppConfig.reload({})

    assert AppConfig.DEBUG is False
    assert AppConfig.ENABLE_DOCS is False
    assert AppConfig.CORS_ORIGINS == []
    assert AppConfig.HOST == "127.0.0.1"
    assert AppConfig.PORT == 8000

    # Optional engines are strictly OFF by default
    assert AppConfig.ENABLE_GLINER is False
    assert AppConfig.GLINER_TIMEOUT_SECONDS == 180.0
    assert AppConfig.ENABLE_OLLAMA is False
    assert AppConfig.OLLAMA_BASE_URL == "http://127.0.0.1:11434"
    assert AppConfig.OLLAMA_MODEL == ""
    assert AppConfig.OLLAMA_ALLOW_INTERNAL_HOST is False
    assert AppConfig.OLLAMA_DISAMBIGUATION_POLICY == "deselect"
    assert AppConfig.OLLAMA_TIMEOUT_SECONDS == 15.0
    assert AppConfig.OLLAMA_DOC_TIMEOUT_SECONDS == 60.0
    assert AppConfig.OLLAMA_CONNECT_TIMEOUT_SECONDS == 2.0
    assert AppConfig.OLLAMA_MAX_CONCURRENCY == 1
    assert AppConfig.OLLAMA_MAX_CANDIDATES_PER_DOC == 25
    assert AppConfig.OLLAMA_CONTEXT_WINDOW_CHARS == 180

    # Local OCR defaults remain intact
    assert AppConfig.ENABLE_OCR is True
    assert AppConfig.OCR_ENGINE == "tesseract"
    assert AppConfig.OCR_LANGUAGE == "spa"
    assert AppConfig.OCR_DPI == 200
    assert AppConfig.OCR_ENABLE_OSD is True

    assert AppConfig.validate_runtime_config() == []


# =====================================================================
# 2. Loading from environment & legacy variable compatibility
# =====================================================================


def test_loads_environment_variables_accurately():
    env = {
        "ANONDOC_ENABLE_GLINER": "true",
        "ANONDOC_GLINER_TIMEOUT": "95.5",
        "ANONDOC_ENABLE_OLLAMA": "1",
        "ANONDOC_OLLAMA_BASE_URL": "http://localhost:11434/",
        "ANONDOC_OLLAMA_MODEL": "llama3.2:3b",
        "ANONDOC_OLLAMA_POLICY": "advisory",
        "ANONDOC_OLLAMA_TIMEOUT": "25.0",
        "ANONDOC_OLLAMA_DOC_TIMEOUT": "120.0",
        "ANONDOC_OLLAMA_CONNECT_TIMEOUT": "4.0",
        "ANONDOC_OLLAMA_MAX_CONCURRENCY": "2",
        "ANONDOC_OLLAMA_MAX_CANDIDATES": "40",
        "ANONDOC_OLLAMA_CONTEXT_WINDOW": "240",
        "ANONDOC_ENABLE_OCR": "false",
        "ANONDOC_OCR_ENGINE": "paddleocr",
        "ANONDOC_OCR_LANG": "spa+eng",
        "ANONDOC_OCR_DPI": "300",
        "ANONDOC_MAX_PAGES": "200",
        "ANONDOC_CORS_ORIGINS": "https://a.example, https://b.example ",
    }
    AppConfig.reload(env)

    assert AppConfig.ENABLE_GLINER is True
    assert AppConfig.GLINER_TIMEOUT_SECONDS == 95.5
    assert AppConfig.ENABLE_OLLAMA is True
    assert AppConfig.OLLAMA_BASE_URL == "http://localhost:11434/"
    assert AppConfig.OLLAMA_MODEL == "llama3.2:3b"
    assert AppConfig.OLLAMA_DISAMBIGUATION_POLICY == "advisory"
    assert AppConfig.OLLAMA_TIMEOUT_SECONDS == 25.0
    assert AppConfig.OLLAMA_DOC_TIMEOUT_SECONDS == 120.0
    assert AppConfig.OLLAMA_CONNECT_TIMEOUT_SECONDS == 4.0
    assert AppConfig.OLLAMA_MAX_CONCURRENCY == 2
    assert AppConfig.OLLAMA_MAX_CANDIDATES_PER_DOC == 40
    assert AppConfig.OLLAMA_CONTEXT_WINDOW_CHARS == 240
    assert AppConfig.ENABLE_OCR is False
    assert AppConfig.OCR_ENGINE == "paddleocr"
    assert AppConfig.OCR_LANGUAGE == "spa+eng"
    assert AppConfig.OCR_DPI == 300
    assert AppConfig.MAX_PAGES_LIMIT == 200
    assert AppConfig.CORS_ORIGINS == ["https://a.example", "https://b.example"]
    assert AppConfig.validate_runtime_config() == []


def test_legacy_ollama_env_names_supported_with_anondoc_precedence():
    # Legacy names work when ANONDOC_OLLAMA_* are unset
    AppConfig.reload({
        "OLLAMA_BASE_URL": "http://localhost:11434",
        "OLLAMA_MODEL": "qwen2.5:3b",
    })
    assert AppConfig.OLLAMA_BASE_URL == "http://localhost:11434"
    assert AppConfig.OLLAMA_MODEL == "qwen2.5:3b"

    # Whitespace-only ANONDOC_OLLAMA_* falls back cleanly to legacy names
    AppConfig.reload({
        "ANONDOC_OLLAMA_BASE_URL": "   ",
        "OLLAMA_BASE_URL": "http://127.0.0.1:11434",
        "ANONDOC_OLLAMA_MODEL": "  ",
        "OLLAMA_MODEL": "mistral:7b",
    })
    assert AppConfig.OLLAMA_BASE_URL == "http://127.0.0.1:11434"
    assert AppConfig.OLLAMA_MODEL == "mistral:7b"

    # Explicit ANONDOC_OLLAMA_* takes precedence over legacy names
    AppConfig.reload({
        "ANONDOC_OLLAMA_BASE_URL": "http://localhost:11434",
        "OLLAMA_BASE_URL": "http://127.0.0.1:9999",
        "ANONDOC_OLLAMA_MODEL": "llama3.2:3b",
        "OLLAMA_MODEL": "legacy-model",
    })
    assert AppConfig.OLLAMA_BASE_URL == "http://localhost:11434"
    assert AppConfig.OLLAMA_MODEL == "llama3.2:3b"


# =====================================================================
# 3. Independent toggling of GLiNER & Ollama + detector initialization
# =====================================================================


@pytest.mark.parametrize(
    "enable_gliner,enable_ollama",
    [
        (False, False),
        (True, False),
        (False, True),
        (True, True),
    ],
)
def test_independent_engine_toggles_and_detector_initialization(
    monkeypatch, enable_gliner, enable_ollama
):
    # Prevent GLiNER from attempting any model import/download during unit tests
    monkeypatch.setattr(GLiNERDetector, "_load_model", lambda self: None)

    AppConfig.reload({
        "ANONDOC_ENABLE_GLINER": "true" if enable_gliner else "false",
        "ANONDOC_GLINER_TIMEOUT": "75.0",
        "ANONDOC_ENABLE_OLLAMA": "true" if enable_ollama else "false",
        "ANONDOC_OLLAMA_BASE_URL": "http://127.0.0.1:11434",
        "ANONDOC_OLLAMA_MODEL": "llama3.2:3b",
        "ANONDOC_OLLAMA_POLICY": "filter",
    })

    detector = build_detector()

    if not enable_gliner and not enable_ollama:
        assert isinstance(detector, HybridPIIDetector)
        return

    assert isinstance(detector, CompositePIIDetector)
    if enable_gliner:
        assert isinstance(detector.semantic_detector, GLiNERDetector)
        assert detector.semantic_detector.inference_timeout_seconds == 75.0
        detector.semantic_detector.close()
    else:
        assert detector.semantic_detector is None

    if enable_ollama:
        assert detector.disambiguator is not None
        assert detector.disambiguator.model == "llama3.2:3b"
        assert detector.disambiguator.client.base_url == "http://127.0.0.1:11434"
        assert detector.disambiguation_policy.action == "filter"
    else:
        assert detector.disambiguator is None


# =====================================================================
# 4. Podman/Docker host connectivity & SSRF guardrails
# =====================================================================


@pytest.mark.parametrize(
    "host_url",
    [
        "http://host.containers.internal:11434",
        "http://host.docker.internal:11434",
    ],
)
def test_container_host_aliases_require_explicit_opt_in_and_preserve_ssrf(host_url):
    # Rejected by default (loopback-only policy)
    with pytest.raises(OllamaSecurityError):
        validate_ollama_base_url(host_url, allow_internal_host=False)

    # Allowed only when explicitly enabled via ANONDOC_OLLAMA_ALLOW_INTERNAL_HOST=true
    assert validate_ollama_base_url(host_url, allow_internal_host=True) == host_url


def test_podman_host_config_integrates_with_detector_factory():
    # Without opt-in flag, host.containers.internal is rejected and detector falls back safely
    AppConfig.reload({
        "ANONDOC_ENABLE_OLLAMA": "true",
        "ANONDOC_OLLAMA_BASE_URL": "http://host.containers.internal:11434",
        "ANONDOC_OLLAMA_ALLOW_INTERNAL_HOST": "false",
        "ANONDOC_OLLAMA_MODEL": "llama3.2:3b",
    })
    assert "invalid_ollama_base_url" in AppConfig.validate_runtime_config()
    assert isinstance(build_detector(), HybridPIIDetector)

    # With explicit opt-in flag, Podman host alias is accepted
    AppConfig.reload({
        "ANONDOC_ENABLE_OLLAMA": "true",
        "ANONDOC_OLLAMA_BASE_URL": "http://host.containers.internal:11434",
        "ANONDOC_OLLAMA_ALLOW_INTERNAL_HOST": "true",
        "ANONDOC_OLLAMA_MODEL": "llama3.2:3b",
    })
    assert AppConfig.validate_runtime_config() == []
    det = build_detector()
    assert isinstance(det, CompositePIIDetector)
    assert det.disambiguator is not None
    assert det.disambiguator.client.base_url == "http://host.containers.internal:11434"


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "https://api.openai.com",
        "http://169.254.169.254/latest/meta-data",
        "http://[::ffff:169.254.169.254]:11434",
        "http://8.8.8.8:11434",
        "http://0.0.0.0:11434",
        "http://evil.containers.internal:11434",
        "http://user:pass@host.containers.internal:11434",
    ],
)
def test_unsafe_urls_remain_blocked_even_when_internal_host_enabled(unsafe_url):
    AppConfig.reload({
        "ANONDOC_ENABLE_OLLAMA": "true",
        "ANONDOC_OLLAMA_BASE_URL": unsafe_url,
        "ANONDOC_OLLAMA_ALLOW_INTERNAL_HOST": "true",
        "ANONDOC_OLLAMA_MODEL": "llama3.2:3b",
    })
    assert "invalid_ollama_base_url" in AppConfig.validate_runtime_config()
    assert isinstance(build_detector(), HybridPIIDetector)


# =====================================================================
# 5. Rejection & safe fallback on invalid configuration values
# =====================================================================


def test_invalid_booleans_and_numbers_warn_and_use_safe_defaults(caplog):
    with caplog.at_level(logging.WARNING, logger="anondoc.config"):
        AppConfig.reload({
            "ANONDOC_DEBUG": "maybe",
            "ANONDOC_ENABLE_DOCS": "2",
            "ANONDOC_ENABLE_GLINER": "tru",
            "ANONDOC_ENABLE_OLLAMA": "enable_please",
            "ANONDOC_OLLAMA_ALLOW_INTERNAL_HOST": "sure",
            "ANONDOC_ENABLE_OCR": "not_a_bool",
            "ANONDOC_OCR_ENABLE_OSD": "invalid",
            "ANONDOC_OLLAMA_POLICY": "delete_everything",
            "ANONDOC_OCR_ENGINE": "unknown_engine",
            "ANONDOC_PORT": "99999",
            "ANONDOC_MAX_PAGES": "-5",
            "ANONDOC_OCR_DPI": "not_int",
            "ANONDOC_OCR_CONFIDENCE_THRESHOLD": "nan",
            "ANONDOC_VISUAL_REDACTION_MARGIN_PTS": "inf",
            "ANONDOC_MAX_ZIP_RATIO": "0.1",
        })

    # Never unexpectedly activates disabled options or disables default-on OCR
    assert AppConfig.DEBUG is False
    assert AppConfig.ENABLE_DOCS is False
    assert AppConfig.ENABLE_GLINER is False
    assert AppConfig.ENABLE_OLLAMA is False
    assert AppConfig.OLLAMA_ALLOW_INTERNAL_HOST is False
    assert AppConfig.ENABLE_OCR is True
    assert AppConfig.OCR_ENABLE_OSD is True

    # Invalid choices and out-of-range/non-numeric numbers fall back safely
    assert AppConfig.OLLAMA_DISAMBIGUATION_POLICY == "deselect"
    assert AppConfig.OCR_ENGINE == "tesseract"
    assert AppConfig.PORT == 8000
    assert AppConfig.MAX_PAGES_LIMIT == 150
    assert AppConfig.OCR_DPI == 200
    assert AppConfig.OCR_CONFIDENCE_THRESHOLD == 0.65
    assert AppConfig.VISUAL_REDACTION_MARGIN_PTS == 3.0
    assert AppConfig.MAX_DECOMPRESSED_RATIO == 60.0

    # Warnings were emitted (not silent)
    assert any("invalid_bool_config" in rec.message for rec in caplog.records)
    assert any("invalid_choice_config" in rec.message for rec in caplog.records)
    assert any("out_of_range_int_config" in rec.message for rec in caplog.records)


def test_env_helpers_accept_valid_variants_and_reject_invalid():
    assert _env_bool("X", False, environ={"X": "YES"}) is True
    assert _env_bool("X", False, environ={"X": "on"}) is True
    assert _env_bool("X", True, environ={"X": "off"}) is False
    assert _env_bool("X", True, environ={"X": "0"}) is False
    assert _env_bool("X", False, environ={"X": "garbage"}) is False
    assert _env_bool("X", True, environ={"X": "garbage"}) is True

    assert _env_int("N", 10, min_value=1, max_value=20, environ={"N": "15"}) == 15
    assert _env_int("N", 10, min_value=1, max_value=20, environ={"N": "0"}) == 10
    assert _env_float("F", 0.5, min_value=0.0, max_value=1.0, environ={"F": "0.8"}) == 0.8
    assert _env_float("F", 0.5, min_value=0.0, max_value=1.0, environ={"F": "1.5"}) == 0.5
    assert _env_float("F", 0.5, min_value=0.0, max_value=1.0, environ={"F": "inf"}) == 0.5
    assert _env_choice("C", "deselect", ("advisory", "deselect", "filter"), environ={"C": "FILTER"}) == "filter"
    assert _env_choice("C", "deselect", ("advisory", "deselect", "filter"), environ={"C": "bad"}) == "deselect"
    assert _env_int_clamped("CI", 5, 1, 10, environ={"CI": "99"}) == 10
    assert _env_float_clamped("CF", 5.0, 1.0, 10.0, environ={"CF": "-inf"}) == 5.0


def test_validate_runtime_config_reports_cross_field_issues():
    AppConfig.reload({
        "ANONDOC_ENABLE_OLLAMA": "true",
        "ANONDOC_OLLAMA_BASE_URL": "http://127.0.0.1:11434",
        "ANONDOC_OLLAMA_MODEL": "",
        "ANONDOC_OLLAMA_TIMEOUT": "30.0",
        "ANONDOC_OLLAMA_DOC_TIMEOUT": "10.0",
        "ANONDOC_OCR_CONFIDENCE_THRESHOLD": "0.3",
        "ANONDOC_OCR_MIN_READABLE_CONFIDENCE": "0.8",
    })
    issues = AppConfig.validate_runtime_config()
    assert "invalid_ollama_model" in issues
    assert "ollama_doc_timeout_below_request_timeout" in issues
    assert "ocr_min_readable_above_threshold" in issues


# =====================================================================
# 6. Consistency of .env.example, .gitignore, and docker-compose.yml
# =====================================================================


def test_dotenv_example_matches_safe_defaults_and_gitignore_excludes_real_env():
    env_example = REPO_ROOT / ".env.example"
    assert env_example.is_file(), ".env.example debe existir en la raíz del proyecto"

    entries = _parse_dotenv_file(env_example)

    # Required conservative engine settings
    assert entries["ANONDOC_ENABLE_GLINER"] == "false"
    assert entries["ANONDOC_GLINER_MODEL"] == "urchade/gliner_multi-v2.1"
    assert entries["ANONDOC_GLINER_MODEL_REVISION"] == "443d26d654e0324125a96bebd8e796c14ff2efe6"
    assert entries["ANONDOC_ENABLE_OLLAMA"] == "false"
    assert entries["ANONDOC_OLLAMA_BASE_URL"] == "http://127.0.0.1:11434"
    assert entries["ANONDOC_OLLAMA_MODEL"] == ""
    assert entries["ANONDOC_OLLAMA_ALLOW_INTERNAL_HOST"] == "false"
    assert entries["ANONDOC_DEBUG"] == "false"
    assert entries["ANONDOC_ENABLE_DOCS"] == "false"

    # Loading .env.example into AppConfig produces zero runtime validation issues
    AppConfig.reload(entries)
    assert AppConfig.ENABLE_GLINER is False
    assert AppConfig.ENABLE_OLLAMA is False
    assert AppConfig.OLLAMA_ALLOW_INTERNAL_HOST is False
    assert AppConfig.ENABLE_OCR is True
    assert AppConfig.validate_runtime_config() == []

    # .gitignore excludes .env and .env.* while keeping .env.example tracked
    gitignore_lines = [
        line.strip()
        for line in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    ]
    assert ".env" in gitignore_lines
    assert "!.env.example" in gitignore_lines


def test_docker_compose_uses_env_file_without_shadowing_and_preserves_hardening():
    compose_path = REPO_ROOT / "docker-compose.yml"
    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))

    services = data.get("services") or {}
    assert set(services.keys()) == {"gliner-init", "anondoc"}, "Solo deben existir gliner-init y anondoc (sin servicio Ollama)"
    init_svc = services["gliner-init"]
    svc = services["anondoc"]

    # Both services load .env via env_file using string syntax compatible with podman-compose 1.0.6 and Docker Compose
    assert init_svc.get("env_file") == [".env"]
    assert svc.get("env_file") == [".env"]

    # Both services share the same image and persistent HF cache volume
    assert init_svc.get("image") == svc.get("image")
    assert "anondoc_hf_cache" in (data.get("volumes") or {})
    assert any(v.startswith("anondoc_hf_cache:/app/.cache/huggingface") for v in (init_svc.get("volumes") or []))
    assert any(v.startswith("anondoc_hf_cache:/app/.cache/huggingface") for v in (svc.get("volumes") or []))

    # Init service runs model prep with network enabled, runtime runs strictly offline
    init_env = dict(item.split("=", 1) for item in (init_svc.get("environment") or []))
    assert init_env["HF_HUB_OFFLINE"] == "0"
    assert init_env["TRANSFORMERS_OFFLINE"] == "0"
    assert init_svc.get("restart") == "no"
    assert init_svc["read_only"] is True
    assert init_svc["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in init_svc["security_opt"]

    # Runtime environment entries must only contain container-runtime invariants, never shadowing .env engine/OCR keys
    raw_env = svc.get("environment") or []
    env_keys = {item.split("=", 1)[0].strip() for item in raw_env}
    assert env_keys == {
        "ANONDOC_HOST",
        "ANONDOC_PORT",
        "ANONDOC_TEMP_DIR",
        "TMPDIR",
        "HF_HOME",
        "HF_HUB_CACHE",
        "HF_HUB_OFFLINE",
        "TRANSFORMERS_OFFLINE",
    }
    runtime_env = dict(item.split("=", 1) for item in raw_env)
    assert runtime_env["HF_HUB_OFFLINE"] == "1"
    assert runtime_env["TRANSFORMERS_OFFLINE"] == "1"

    # Startup dependency waits for gliner-init completion
    assert svc.get("depends_on", {}).get("gliner-init", {}).get("condition") == "service_completed_successfully"

    # Existing hardening and resource controls preserved
    assert svc["ports"] == ["127.0.0.1:8000:8000"]
    assert svc["read_only"] is True
    assert svc["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in svc["security_opt"]
    assert svc["pids_limit"] == 512
    assert svc["mem_limit"] == "4g"
    assert svc["cpus"] == 2.0
    assert svc["restart"] == "unless-stopped"
    assert any(t.startswith("/tmp/anondoc:") for t in svc["tmpfs"])
