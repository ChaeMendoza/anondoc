"""
Extensible engine registry for Benchmark v2.

Supports evaluating individual engines and hybrid compositions:
- `deterministic`       : HybridPIIDetector (always available, 0 external deps)
- `gliner`              : GLiNERDetector standalone (strictly offline, optional)
- `hybrid_gliner`       : CompositePIIDetector(HybridPIIDetector + GLiNERDetector) (strictly offline, optional)
- `ollama_disambiguate` : CompositePIIDetector(HybridPIIDetector + OllamaContextualDisambiguator) (local opt-in)
- `hybrid_ollama`       : CompositePIIDetector(HybridPIIDetector + GLiNERDetector + OllamaContextualDisambiguator)
"""
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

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


@dataclass
class EngineResolution:
    """Outcome of attempting to instantiate a benchmark target engine."""
    name: str
    status: str  # "ready" | "not_evaluated" | "error"
    available: bool
    detector: Optional[IPIIDetector] = None
    reason: Optional[str] = None
    config: Dict[str, Any] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)


EngineFactory = Callable[[Dict[str, Any]], EngineResolution]


def _force_offline_env() -> Dict[str, Optional[str]]:
    """Ensures optional local model loaders never trigger unintended network downloads."""
    prev = {
        "HF_HUB_OFFLINE": os.environ.get("HF_HUB_OFFLINE"),
        "TRANSFORMERS_OFFLINE": os.environ.get("TRANSFORMERS_OFFLINE"),
    }
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    return prev


def _restore_env(prev: Dict[str, Optional[str]]) -> None:
    for k, v in prev.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def _build_deterministic(_opts: Dict[str, Any]) -> EngineResolution:
    return EngineResolution(
        name="deterministic",
        status="ready",
        available=True,
        detector=HybridPIIDetector(),
        config={"stage": "deterministic", "detector_class": "HybridPIIDetector", "mode": "deterministic"},
    )


def _load_gliner_offline(opts: Dict[str, Any]) -> Tuple[GLiNERDetector, str, float]:
    model_name = opts.get("gliner_model", "urchade/gliner_multi-v2.1")
    threshold = float(opts.get("gliner_threshold", 0.50))
    prev = _force_offline_env()
    try:
        detector = GLiNERDetector(model_name=model_name, threshold=threshold)
    finally:
        _restore_env(prev)
    return detector, model_name, threshold


def _build_gliner(opts: Dict[str, Any]) -> EngineResolution:
    detector, model_name, threshold = _load_gliner_offline(opts)
    if not detector.is_ready:
        detector.close()
        return EngineResolution(
            name="gliner",
            status="not_evaluated",
            available=False,
            detector=None,
            reason=(
                "GLiNER no disponible en el entorno local (paquete 'gliner' o pesos offline de "
                f"'{model_name}' ausentes); motor no evaluado."
            ),
            config={"detector_class": "GLiNERDetector", "model_name": model_name, "threshold": threshold},
            warnings=["Motor 'gliner' omitido: sin paquete o pesos locales; no se simulan resultados."],
        )
    return EngineResolution(
        name="gliner",
        status="ready",
        available=True,
        detector=detector,
        config={"detector_class": "GLiNERDetector", "model_name": model_name, "threshold": threshold},
    )


def _build_hybrid_gliner(opts: Dict[str, Any]) -> EngineResolution:
    gliner_res = _build_gliner(opts)
    if not gliner_res.available or gliner_res.detector is None:
        return EngineResolution(
            name="hybrid_gliner",
            status="not_evaluated",
            available=False,
            detector=None,
            reason=(
                "Composición híbrida determinista + GLiNER no evaluada porque GLiNER no está disponible "
                "en el entorno local (paquete o pesos offline ausentes)."
            ),
            config={"detector_class": "CompositePIIDetector", **gliner_res.config},
            warnings=["Motor 'hybrid_gliner' omitido: GLiNER ausente; no se simulan resultados."],
        )
    comp = CompositePIIDetector(
        deterministic_detector=HybridPIIDetector(),
        semantic_detector=gliner_res.detector,
    )
    return EngineResolution(
        name="hybrid_gliner",
        status="ready",
        available=True,
        detector=comp,
        config={
            "stage": "hybrid_semantic",
            "detector_class": "CompositePIIDetector",
            "layers": ["deterministic", "gliner"],
            **gliner_res.config,
        },
    )


def _resolve_ollama_disambiguator(
    opts: Dict[str, Any],
) -> Tuple[Optional[IContextualDisambiguator], str, Optional[str], Dict[str, Any], List[str]]:
    policy_name = str(opts.get("ollama_policy") or "filter").strip().lower()
    injected = opts.get("ollama_disambiguator")
    if injected is not None:
        cfg = {
            "ollama_mode": "injected_test_double",
            "ollama_model": getattr(injected, "model", "simulated"),
            "policy": policy_name,
        }
        if not injected.is_available():
            return (
                None,
                "not_evaluated",
                "Desambiguador Ollama inyectado reportó no disponibilidad; motor no evaluado.",
                cfg,
                ["Desambiguador Ollama no disponible; no se simulan resultados."],
            )
        return injected, "ready", None, cfg, []

    base_url = str(opts.get("ollama_base_url") or AppConfig.OLLAMA_BASE_URL).strip()
    model = str(opts.get("ollama_model") or AppConfig.OLLAMA_MODEL).strip()
    timeout_s = float(opts.get("ollama_timeout") or AppConfig.OLLAMA_TIMEOUT_SECONDS)
    doc_timeout_s = float(opts.get("ollama_doc_timeout") or AppConfig.OLLAMA_DOC_TIMEOUT_SECONDS)
    allow_internal = bool(opts.get("ollama_allow_internal_host", AppConfig.OLLAMA_ALLOW_INTERNAL_HOST))
    cfg = {
        "ollama_base_url": base_url,
        "ollama_model": model or None,
        "ollama_timeout_s": timeout_s,
        "ollama_doc_timeout_s": doc_timeout_s,
        "policy": policy_name,
    }

    if not model:
        return (
            None,
            "not_evaluated",
            "No se configuró un modelo local de Ollama (--ollama-model / ANONDOC_OLLAMA_MODEL); motor no evaluado.",
            cfg,
            ["Ollama omitido: modelo no especificado; no se descargan ni simulan modelos."],
        )

    try:
        disamb = OllamaContextualDisambiguator(
            model=model,
            base_url=base_url,
            timeout_seconds=timeout_s,
            doc_timeout_seconds=doc_timeout_s,
            connect_timeout_seconds=AppConfig.OLLAMA_CONNECT_TIMEOUT_SECONDS,
            max_concurrency=1,
            max_candidates_per_doc=int(opts.get("ollama_max_candidates", AppConfig.OLLAMA_MAX_CANDIDATES_PER_DOC)),
            context_window_chars=int(opts.get("ollama_context_window", AppConfig.OLLAMA_CONTEXT_WINDOW_CHARS)),
            allow_internal_host=allow_internal,
        )
    except OllamaSecurityError as exc:
        return (
            None,
            "error",
            f"Configuración Ollama rechazada por política de seguridad local: {exc}",
            cfg,
            ["URL de Ollama rechazada por política local (solo loopback permitido por defecto)."],
        )

    if not disamb.is_available():
        return (
            None,
            "not_evaluated",
            (
                f"Servicio local Ollama ({base_url}) no accesible o modelo '{model}' "
                "no instalado localmente; motor no evaluado."
            ),
            cfg,
            ["Motor Ollama omitido: servicio inaccesible o modelo ausente; no se simulan resultados."],
        )

    return disamb, "ready", None, cfg, []


def _build_ollama_disambiguate(opts: Dict[str, Any]) -> EngineResolution:
    disamb, status, reason, cfg, warnings = _resolve_ollama_disambiguator(opts)
    if disamb is None:
        return EngineResolution(
            name="ollama_disambiguate",
            status=status,
            available=False,
            detector=None,
            reason=reason,
            config={"stage": "contextual_disambiguation", "detector_class": "CompositePIIDetector", **cfg},
            warnings=warnings,
        )

    policy = DisambiguationPolicy.from_name(cfg.get("policy", "filter"))
    comp = CompositePIIDetector(
        deterministic_detector=HybridPIIDetector(),
        semantic_detector=None,
        disambiguator=disamb,
        disambiguation_policy=policy,
        context_window_chars=int(opts.get("ollama_context_window", AppConfig.OLLAMA_CONTEXT_WINDOW_CHARS)),
    )
    return EngineResolution(
        name="ollama_disambiguate",
        status="ready",
        available=True,
        detector=comp,
        config={
            "stage": "contextual_disambiguation",
            "detector_class": "CompositePIIDetector",
            "layers": ["deterministic", "ollama"],
            **cfg,
        },
        warnings=warnings,
    )


def _build_hybrid_ollama(opts: Dict[str, Any]) -> EngineResolution:
    disamb, o_status, o_reason, o_cfg, o_warnings = _resolve_ollama_disambiguator(opts)
    if disamb is None:
        return EngineResolution(
            name="hybrid_ollama",
            status=o_status,
            available=False,
            detector=None,
            reason=o_reason,
            config={"stage": "hybrid_full", "detector_class": "CompositePIIDetector", **o_cfg},
            warnings=o_warnings,
        )

    injected_sem = opts.get("semantic_detector")
    if injected_sem is not None:
        sem_det = injected_sem
        sem_cfg: Dict[str, Any] = {"semantic_mode": "injected_test_double"}
    else:
        gliner_res = _build_gliner(opts)
        if not gliner_res.available or gliner_res.detector is None:
            return EngineResolution(
                name="hybrid_ollama",
                status="not_evaluated",
                available=False,
                detector=None,
                reason=(
                    "Composición híbrida completa (determinista + GLiNER + Ollama) no evaluada porque GLiNER "
                    "no está disponible localmente; utilice 'ollama_disambiguate' para evaluar determinista + Ollama."
                ),
                config={
                    "stage": "hybrid_full",
                    "detector_class": "CompositePIIDetector",
                    **gliner_res.config,
                    **o_cfg,
                },
                warnings=[
                    "Motor 'hybrid_ollama' omitido: GLiNER ausente localmente; no se mezcla con 'ollama_disambiguate'."
                ],
            )
        sem_det = gliner_res.detector
        sem_cfg = gliner_res.config

    policy = DisambiguationPolicy.from_name(o_cfg.get("policy", "filter"))
    comp = CompositePIIDetector(
        deterministic_detector=HybridPIIDetector(),
        semantic_detector=sem_det,
        disambiguator=disamb,
        disambiguation_policy=policy,
        context_window_chars=int(opts.get("ollama_context_window", AppConfig.OLLAMA_CONTEXT_WINDOW_CHARS)),
    )
    return EngineResolution(
        name="hybrid_ollama",
        status="ready",
        available=True,
        detector=comp,
        config={
            "stage": "hybrid_full",
            "detector_class": "CompositePIIDetector",
            "layers": ["deterministic", "gliner", "ollama"],
            **sem_cfg,
            **o_cfg,
        },
        warnings=o_warnings,
    )


class EngineRegistry:
    """Registry of named PII detector engines for Benchmark v2."""

    def __init__(self) -> None:
        self._factories: Dict[str, EngineFactory] = {}
        self.register("deterministic", _build_deterministic)
        self.register("gliner", _build_gliner)
        self.register("hybrid_gliner", _build_hybrid_gliner)
        self.register("ollama_disambiguate", _build_ollama_disambiguate)
        self.register("hybrid_ollama", _build_hybrid_ollama)

    def register(self, name: str, factory: EngineFactory) -> None:
        key = name.strip().lower()
        if not key:
            raise ValueError("El nombre del motor no puede estar vacío.")
        self._factories[key] = factory

    def list_engines(self) -> List[str]:
        return list(self._factories.keys())

    def resolve(self, name: str, opts: Optional[Dict[str, Any]] = None) -> EngineResolution:
        key = name.strip().lower()
        factory = self._factories.get(key)
        if factory is None:
            raise KeyError(f"Motor desconocido '{name}'. Disponibles: {', '.join(self.list_engines())}")
        try:
            return factory(opts or {})
        except Exception as exc:  # noqa: BLE001 - never leak PII, isolate engine init failures
            return EngineResolution(
                name=key,
                status="error",
                available=False,
                detector=None,
                reason=f"Error al inicializar el motor '{key}': {type(exc).__name__}",
                warnings=[f"Fallo en inicialización de '{key}' ({type(exc).__name__})."],
            )


default_registry = EngineRegistry()
