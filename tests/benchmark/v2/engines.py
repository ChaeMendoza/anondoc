"""
Extensible engine registry for Benchmark v2.

Supports evaluating individual engines and hybrid compositions:
- `deterministic` : HybridPIIDetector (always available, 0 external deps)
- `gliner`        : GLiNERDetector standalone (strictly offline, optional)
- `hybrid_gliner` : CompositePIIDetector(HybridPIIDetector + GLiNERDetector) (strictly offline, optional)

Designed so future Phase 3 engines (e.g. `ollama`, `hybrid_ollama`, `hybrid_full`) can be
plugged in via `register_engine(...)` without changing evaluator, schema or CLI logic.
"""
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from anondoc.domain.interfaces import IPIIDetector
from anondoc.infrastructure.detection.composite_detector import CompositePIIDetector
from anondoc.infrastructure.detection.gliner_detector import GLiNERDetector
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
        config={"detector_class": "HybridPIIDetector", "mode": "deterministic"},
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
        config={"detector_class": "CompositePIIDetector", "layers": ["deterministic", "gliner"], **gliner_res.config},
    )


class EngineRegistry:
    """Registry of named PII detector engines for Benchmark v2."""

    def __init__(self) -> None:
        self._factories: Dict[str, EngineFactory] = {}
        self.register("deterministic", _build_deterministic)
        self.register("gliner", _build_gliner)
        self.register("hybrid_gliner", _build_hybrid_gliner)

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
