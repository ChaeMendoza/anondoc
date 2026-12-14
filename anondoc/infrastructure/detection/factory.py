"""Builds the PII detector configured for this deployment."""
import logging
from typing import Optional

from anondoc.config import AppConfig
from anondoc.domain.interfaces import IContextualDisambiguator, IPIIDetector
from anondoc.infrastructure.detection.composite_detector import CompositePIIDetector
from anondoc.infrastructure.detection.disambiguation_policy import DisambiguationPolicy
from anondoc.infrastructure.detection.gliner_detector import GLiNERDetector
from anondoc.infrastructure.detection.ollama_client import OllamaSecurityError
from anondoc.infrastructure.detection.ollama_disambiguator import (
    OllamaContextualDisambiguator,
)
from anondoc.infrastructure.detection.pii_detector import HybridPIIDetector

ops_log = logging.getLogger("anondoc.ops")
security_log = logging.getLogger("anondoc.security")


def _build_ollama_disambiguator() -> Optional[IContextualDisambiguator]:
    if not AppConfig.ENABLE_OLLAMA:
        return None
    try:
        return OllamaContextualDisambiguator(
            model=AppConfig.OLLAMA_MODEL,
            base_url=AppConfig.OLLAMA_BASE_URL,
            timeout_seconds=AppConfig.OLLAMA_TIMEOUT_SECONDS,
            doc_timeout_seconds=AppConfig.OLLAMA_DOC_TIMEOUT_SECONDS,
            connect_timeout_seconds=AppConfig.OLLAMA_CONNECT_TIMEOUT_SECONDS,
            max_concurrency=AppConfig.OLLAMA_MAX_CONCURRENCY,
            max_candidates_per_doc=AppConfig.OLLAMA_MAX_CANDIDATES_PER_DOC,
            context_window_chars=AppConfig.OLLAMA_CONTEXT_WINDOW_CHARS,
            allow_internal_host=AppConfig.OLLAMA_ALLOW_INTERNAL_HOST,
            keep_alive=AppConfig.OLLAMA_KEEP_ALIVE,
        )
    except OllamaSecurityError as exc:
        security_log.error("event=ollama_config_rejected error=%s", type(exc).__name__)
        return None


def build_detector() -> IPIIDetector:
    """
    Deterministic engine by default.
    Opt-in local composition:
    - ANONDOC_ENABLE_GLINER -> adds GLiNER semantic layer
    - ANONDOC_ENABLE_OLLAMA -> adds Ollama contextual disambiguation layer
    """
    enable_gliner = bool(AppConfig.ENABLE_GLINER)
    enable_ollama = bool(AppConfig.ENABLE_OLLAMA)

    if not enable_gliner and not enable_ollama:
        return HybridPIIDetector()

    semantic = GLiNERDetector() if enable_gliner else None
    disambiguator = _build_ollama_disambiguator() if enable_ollama else None
    ollama_rejected = bool(enable_ollama and disambiguator is None)

    if semantic is None and disambiguator is None and not ollama_rejected:
        return HybridPIIDetector()

    policy = DisambiguationPolicy.from_name(AppConfig.OLLAMA_DISAMBIGUATION_POLICY)
    mode_parts = ["deterministic"]
    if semantic is not None:
        mode_parts.append("gliner")
    if disambiguator is not None:
        mode_parts.append("ollama")
    ops_log.info("op=build_detector mode=%s policy=%s ollama_rejected=%s", "+".join(mode_parts), policy.action, ollama_rejected)
    return CompositePIIDetector(
        semantic_detector=semantic,
        disambiguator=disambiguator,
        disambiguation_policy=policy,
        context_window_chars=AppConfig.OLLAMA_CONTEXT_WINDOW_CHARS,
        ollama_config_rejected=ollama_rejected,
    )
