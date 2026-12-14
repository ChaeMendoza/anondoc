"""
GLiNER Local Semantic Detector Adapter.
Implements IPIIDetector using local GLiNER transformer models.
Performs zero-shot span extraction on CPU with strict textual groundedness verification,
strictly local offline loading, and explicit availability state reporting.
"""
import concurrent.futures
import importlib.util
import inspect
import logging
import os
import re
import threading
import time
import uuid
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from anondoc.config import AppConfig
from anondoc.domain.entities import DetectionConfidence, EntityCategory, PIIEntity
from anondoc.domain.interfaces import DetectorBusyError, DetectorInferenceError, IPIIDetector
from anondoc.infrastructure.detection.context_analyzer import ContextAnalyzer
from anondoc.infrastructure.detection.gliner_model_prep import (
    check_cached_gliner_artifacts,
    wait_for_init_lock,
)

ops_log = logging.getLogger("anondoc.ops")
security_log = logging.getLogger("anondoc.security")


class GLiNERBusyError(DetectorBusyError):
    """Raised when GLiNER is already executing an inference and cannot admit new requests."""


class GLiNERAvailabilityStatus(str, Enum):
    """Explicit lifecycle and failure states for the local GLiNER semantic detector."""

    DISABLED = "disabled"
    PACKAGE_MISSING = "package_missing"
    WEIGHTS_MISSING = "weights_missing"
    MODEL_CORRUPTED_OR_INCOMPATIBLE = "model_corrupted_or_incompatible"
    READY = "ready"
    INFERENCE_ERROR = "inference_error"


DEFAULT_SPAN_MAP: Dict[str, EntityCategory] = {
    "persona": EntityCategory.PERSON,
    "nombre completo": EntityCategory.PERSON,
    "dirección residencial": EntityCategory.ADDRESS,
    "dirección física": EntityCategory.ADDRESS,
    "diagnóstico médico": EntityCategory.MEDICAL_DATA,
    "enfermedad o patología": EntityCategory.MEDICAL_DATA,
    "monto financiero": EntityCategory.FINANCIAL_DATA,
}

# Sliding-window chunking parameters calibrated for GLiNER's 384-token window without truncation.
DEFAULT_CHUNK_WORDS: int = 260
DEFAULT_CHUNK_OVERLAP_WORDS: int = 35
_WORD_SPAN_RE = re.compile(r"\S+")


def _detect_effective_cpu_quota() -> Optional[int]:
    """Detects integer CPU quota inside Linux containers (cgroup v2 / v1) to avoid PyTorch thread oversubscription."""
    try:
        with open("/sys/fs/cgroup/cpu.max", "r", encoding="utf-8") as fh:
            parts = fh.read().strip().split()
            if len(parts) == 2 and parts[0] != "max":
                quota = int(parts[0])
                period = int(parts[1])
                if quota > 0 and period > 0:
                    return max(1, int(round(quota / period)))
    except OSError:
        pass
    try:
        with open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us", "r", encoding="utf-8") as fq:
            quota = int(fq.read().strip())
        with open("/sys/fs/cgroup/cpu/cpu.cfs_period_us", "r", encoding="utf-8") as fp:
            period = int(fp.read().strip())
        if quota > 0 and period > 0:
            return max(1, int(round(quota / period)))
    except (OSError, ValueError):
        pass
    return None


def _configure_torch_cpu_threads(configured_threads: int = 0) -> Optional[int]:
    """Configures PyTorch intra-op threads to match container CPU quota and eliminate thread contention."""
    target = int(configured_threads or 0)
    if target <= 0:
        quota = _detect_effective_cpu_quota()
        if quota is not None:
            target = quota
    if target <= 0:
        return None
    try:
        import torch

        current = torch.get_num_threads()
        if current != target:
            torch.set_num_threads(target)
            ops_log.info("op=configure_torch_threads previous=%d target=%d", current, target)
        return target
    except Exception:  # noqa: BLE001
        return None


def split_text_chunks(
    text: str,
    max_words: int = DEFAULT_CHUNK_WORDS,
    overlap_words: int = DEFAULT_CHUNK_OVERLAP_WORDS,
) -> List[Tuple[int, str]]:
    """
    Splits long text blocks into overlapping word-boundary chunks with exact base offsets.
    Short blocks (<= max_words) are returned verbatim as [(0, text)] with zero overhead.
    """
    matches = list(_WORD_SPAN_RE.finditer(text))
    if len(matches) <= max_words:
        return [(0, text)]

    step = max(1, max_words - max(0, min(overlap_words, max_words - 1)))
    chunks: List[Tuple[int, str]] = []
    idx = 0
    total = len(matches)
    while idx < total:
        end_idx = min(total, idx + max_words)
        c_start = matches[idx].start()
        c_end = matches[end_idx - 1].end()
        chunks.append((c_start, text[c_start:c_end]))
        if end_idx >= total:
            break
        idx += step
    return chunks

_CORRUPT_DETAIL_TOKENS = ("corrupted", "not_dir")


def _classify_load_exception(exc: Exception) -> GLiNERAvailabilityStatus:
    if isinstance(exc, (ImportError, ModuleNotFoundError)):
        return GLiNERAvailabilityStatus.PACKAGE_MISSING
    exc_name = type(exc).__name__
    if isinstance(exc, FileNotFoundError) or exc_name in (
        "LocalEntryNotFoundError",
        "EntryNotFoundError",
        "OfflineModeIsEnabled",
        "RepositoryNotFoundError",
        "RevisionNotFoundError",
    ):
        return GLiNERAvailabilityStatus.WEIGHTS_MISSING
    return GLiNERAvailabilityStatus.MODEL_CORRUPTED_OR_INCOMPATIBLE


def _from_pretrained_kwargs(fn: Any, *, device: str, local_files_only: bool) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {}
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params = {}
        has_var_kw = True

    if "local_files_only" in params or has_var_kw:
        kwargs["local_files_only"] = local_files_only
    if "map_location" in params or has_var_kw:
        kwargs["map_location"] = device
    return kwargs


class GLiNERDetector(IPIIDetector):
    """Local semantic PII detector powered by GLiNER bi-encoder models on CPU."""

    def __init__(
        self,
        model_name: Optional[str] = None,
        threshold: float = 0.50,
        labels_map: Optional[Dict[str, EntityCategory]] = None,
        device: str = "cpu",
        inference_timeout_seconds: Optional[float] = None,
        revision: Optional[str] = None,
        local_files_only: bool = True,
    ):
        self.model_name = (model_name or AppConfig.GLINER_MODEL).strip()
        if revision is not None:
            self.revision = revision.strip()
        elif self.model_name == AppConfig.GLINER_MODEL:
            self.revision = AppConfig.GLINER_MODEL_REVISION
        else:
            self.revision = ""
        self.threshold = threshold
        self.labels_map = labels_map or DEFAULT_SPAN_MAP
        self.labels = list(self.labels_map.keys())
        self.device = device
        self.local_files_only = bool(local_files_only)
        self.inference_timeout_seconds = (
            inference_timeout_seconds
            if inference_timeout_seconds is not None
            else float(AppConfig.GLINER_TIMEOUT_SECONDS)
        )
        self._model = None
        self._availability_status: GLiNERAvailabilityStatus = GLiNERAvailabilityStatus.WEIGHTS_MISSING
        self._availability_detail: str = ""
        self._last_inference_error: Optional[str] = None
        self._load_duration_ms: Optional[float] = None
        self._load_model()
        # Bounded admission: at most 1 active/pending inference per instance.
        self._admission_slot = threading.Semaphore(1)
        # Persistent bounded executor to prevent thread churn, enforce concurrency limit = 1,
        # and eliminate caller-blocking on ThreadPoolExecutor.__exit__ during timeouts.
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="gliner_inference",
        )

    def close(self) -> None:
        """Closes the background inference executor cleanly, cancelling pending tasks."""
        if hasattr(self, "_executor") and self._executor:
            self._executor.shutdown(wait=False, cancel_futures=True)

    def __del__(self) -> None:
        self.close()

    def _load_model(self) -> None:
        # 1. Verify Python package installation explicitly before touching cache
        if importlib.util.find_spec("gliner") is None:
            self._model = None
            self._availability_status = GLiNERAvailabilityStatus.PACKAGE_MISSING
            self._availability_detail = "package_not_installed"
            security_log.warning(
                "event=gliner_load_failed status=%s model=%s",
                self._availability_status.value,
                self.model_name,
            )
            return

        try:
            from gliner import GLiNER
        except Exception as exc:  # noqa: BLE001
            self._model = None
            self._availability_status = _classify_load_exception(exc)
            self._availability_detail = type(exc).__name__
            security_log.warning(
                "event=gliner_load_failed status=%s error=%s",
                self._availability_status.value,
                type(exc).__name__,
            )
            return

        # 2. If a concurrent one-shot `gliner-init` process is populating the cache, wait cleanly
        wait_for_init_lock(timeout_seconds=120.0, poll_interval=1.0)

        # 3. Validate cached artifacts strictly offline before invoking from_pretrained
        load_target = self.model_name
        if self.local_files_only:
            ok_cache, detail, local_dir, _backbone = check_cached_gliner_artifacts(
                self.model_name,
                revision=self.revision or None,
            )
            if not ok_cache or local_dir is None:
                self._model = None
                if any(tok in detail for tok in _CORRUPT_DETAIL_TOKENS):
                    self._availability_status = GLiNERAvailabilityStatus.MODEL_CORRUPTED_OR_INCOMPATIBLE
                else:
                    self._availability_status = GLiNERAvailabilityStatus.WEIGHTS_MISSING
                self._availability_detail = detail
                security_log.warning(
                    "event=gliner_load_failed status=%s detail=%s model=%s",
                    self._availability_status.value,
                    detail,
                    self.model_name,
                )
                return
            load_target = str(local_dir)

        # 4. Load real model strictly from local cache on CPU (never download during runtime)
        prev_hf_offline = os.environ.get("HF_HUB_OFFLINE")
        prev_tf_offline = os.environ.get("TRANSFORMERS_OFFLINE")
        if self.local_files_only:
            os.environ["HF_HUB_OFFLINE"] = "1"
            os.environ["TRANSFORMERS_OFFLINE"] = "1"
        t0 = time.perf_counter()
        try:
            _configure_torch_cpu_threads(AppConfig.GLINER_THREADS)
            ops_log.info("op=load_model model=%s device=%s offline=%s", self.model_name, self.device, self.local_files_only)
            kwargs = _from_pretrained_kwargs(
                GLiNER.from_pretrained,
                device=self.device,
                local_files_only=self.local_files_only,
            )
            model = GLiNER.from_pretrained(load_target, **kwargs)
            if hasattr(model, "to"):
                model.to(self.device)
            if hasattr(model, "eval"):
                model.eval()
            self._model = model
            self._load_duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self._availability_status = GLiNERAvailabilityStatus.READY
            self._availability_detail = "ok"
            ops_log.info(
                "op=load_model status=ready model=%s device=%s duration_ms=%.1f",
                self.model_name,
                self.device,
                self._load_duration_ms,
            )
        except Exception as exc:  # noqa: BLE001
            self._model = None
            self._availability_status = _classify_load_exception(exc)
            self._availability_detail = type(exc).__name__
            security_log.warning(
                "event=gliner_load_failed status=%s error=%s",
                self._availability_status.value,
                type(exc).__name__,
            )
        finally:
            if self.local_files_only:
                if prev_hf_offline is None:
                    os.environ.pop("HF_HUB_OFFLINE", None)
                else:
                    os.environ["HF_HUB_OFFLINE"] = prev_hf_offline
                if prev_tf_offline is None:
                    os.environ.pop("TRANSFORMERS_OFFLINE", None)
                else:
                    os.environ["TRANSFORMERS_OFFLINE"] = prev_tf_offline

    @property
    def is_ready(self) -> bool:
        return self._model is not None

    @property
    def availability_status(self) -> GLiNERAvailabilityStatus:
        if self._model is not None:
            if getattr(self, "_last_inference_error", None):
                return GLiNERAvailabilityStatus.INFERENCE_ERROR
            return GLiNERAvailabilityStatus.READY
        return getattr(self, "_availability_status", GLiNERAvailabilityStatus.WEIGHTS_MISSING)

    @property
    def availability_detail(self) -> str:
        if self._model is not None:
            err = getattr(self, "_last_inference_error", None)
            return err if err else "ok"
        return getattr(self, "_availability_detail", "")

    def status_report(self) -> Dict[str, Any]:
        return {
            "status": self.availability_status.value,
            "is_ready": self.is_ready,
            "model_name": getattr(self, "model_name", AppConfig.GLINER_MODEL),
            "revision": getattr(self, "revision", AppConfig.GLINER_MODEL_REVISION),
            "device": getattr(self, "device", "cpu"),
            "detail": self.availability_detail,
            "load_duration_ms": getattr(self, "_load_duration_ms", None),
        }

    def detect_entities(self, text_blocks: List[Dict[str, Any]]) -> List[PIIEntity]:
        if not self._model or not text_blocks:
            return []

        # 1. Bounded admission: reject new requests immediately when busy without enqueuing
        if not self._admission_slot.acquire(blocking=False):
            security_log.warning("event=gliner_detector_busy action=reject_without_queue")
            raise GLiNERBusyError(
                "El detector semántico local (GLiNER) está ocupado procesando otra solicitud. "
                "Solicitud rechazada sin encolar para proteger recursos de CPU y memoria."
            )

        # 2. Cooperative cancellation + deadline checked before every chunk so timeouts
        # stop CPU work promptly instead of leaving orphaned threads starving Ollama.
        cancel_event = threading.Event()
        chunk_words = int(getattr(AppConfig, "GLINER_CHUNK_WORDS", DEFAULT_CHUNK_WORDS) or DEFAULT_CHUNK_WORDS)
        chunk_overlap = int(
            getattr(AppConfig, "GLINER_CHUNK_OVERLAP_WORDS", DEFAULT_CHUNK_OVERLAP_WORDS)
            if getattr(AppConfig, "GLINER_CHUNK_OVERLAP_WORDS", None) is not None
            else DEFAULT_CHUNK_OVERLAP_WORDS
        )
        progress = {"completed_chunks": 0, "total_chunks": 0}
        deadline = time.monotonic() + self.inference_timeout_seconds

        # Worker routine running within the bounded single-worker executor
        def _execute_inference():
            try:
                prepared: List[Tuple[int, Dict[str, Any], List[Tuple[int, str]]]] = []
                total_chunks = 0
                for block_idx, block in enumerate(text_blocks):
                    text = block.get("text", "")
                    if not text.strip():
                        continue
                    chunks = split_text_chunks(text, max_words=chunk_words, overlap_words=chunk_overlap)
                    prepared.append((block_idx, block, chunks))
                    total_chunks += len(chunks)
                progress["total_chunks"] = total_chunks

                results = []
                for block_idx, block, chunks in prepared:
                    if cancel_event.is_set() or time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Inferencia GLiNER cancelada al exceder {self.inference_timeout_seconds}s"
                        )
                    block_preds: List[Dict[str, Any]] = []
                    for base_offset, chunk_text in chunks:
                        if cancel_event.is_set() or time.monotonic() >= deadline:
                            raise TimeoutError(
                                f"Inferencia GLiNER cancelada al exceder {self.inference_timeout_seconds}s"
                            )
                        chunk_preds = self._model.predict_entities(
                            chunk_text,
                            self.labels,
                            threshold=self.threshold,
                            flat_ner=True,
                        )
                        progress["completed_chunks"] += 1
                        for p in chunk_preds or ():
                            if base_offset == 0:
                                block_preds.append(p)
                            else:
                                adjusted = dict(p)
                                if isinstance(adjusted.get("start"), int):
                                    adjusted["start"] = adjusted["start"] + base_offset
                                if isinstance(adjusted.get("end"), int):
                                    adjusted["end"] = adjusted["end"] + base_offset
                                block_preds.append(adjusted)
                    results.append((block_idx, block, block_preds))
                return results
            finally:
                # 4. Maintain admission control until the inference actually exits
                self._admission_slot.release()

        future = self._executor.submit(_execute_inference)

        try:
            raw_results = future.result(timeout=self.inference_timeout_seconds)
            self._last_inference_error = None
        except (concurrent.futures.TimeoutError, TimeoutError):
            # 3. Signal cooperative cancellation immediately so the worker halts after the current chunk
            cancel_event.set()
            if not future.running() and future.cancel():
                # Task cancelled before running; release the admission slot
                self._admission_slot.release()
            self._last_inference_error = "TimeoutError"
            security_log.warning(
                "event=gliner_inference_timeout limit=%.2fs completed_chunks=%d total_chunks=%d",
                self.inference_timeout_seconds,
                progress["completed_chunks"],
                progress["total_chunks"],
            )
            raise TimeoutError(
                f"Inferencia GLiNER excedió el tiempo límite de {self.inference_timeout_seconds}s"
            )
        except Exception as exc:
            self._last_inference_error = type(exc).__name__
            security_log.warning("event=gliner_inference_error error=%s", type(exc).__name__)
            raise DetectorInferenceError(
                "Error durante la inferencia del motor semántico local."
            ) from None

        # 5. Transform raw predictions into domain PIIEntity objects (deduplicating overlap chunks)
        all_entities: List[PIIEntity] = []
        for block_idx, block, raw_predictions in raw_results:
            text = block.get("text", "")
            page_or_section = str(block.get("page_or_section", "1"))
            best_by_span: Dict[Tuple[EntityCategory, int, int], Tuple[float, PIIEntity]] = {}
            for pred in raw_predictions:
                label = pred.get("label")
                start = pred.get("start")
                end = pred.get("end")
                matched_text = pred.get("text", "")
                score = float(pred.get("score", 0.0))

                category = self.labels_map.get(label)
                if not category:
                    continue

                # Strict span groundedness verification: the substring must match character-by-character
                if (
                    not isinstance(start, int)
                    or not isinstance(end, int)
                    or start < 0
                    or end > len(text)
                    or text[start:end] != matched_text
                ):
                    security_log.warning(
                        "event=gliner_span_mismatch start=%s end=%s expected_len=%d",
                        start,
                        end,
                        len(matched_text),
                    )
                    continue

                # Exclude obvious false positive phrases like institutional names
                if ContextAnalyzer.is_common_institutional_phrase(matched_text):
                    continue

                # Institutions, offices, roles and document terms are not personal data
                if category in (EntityCategory.PERSON, EntityCategory.ADDRESS) and (
                    ContextAnalyzer.is_nonpersonal_semantic_span(
                        matched_text, text, start, category_is_address=category == EntityCategory.ADDRESS
                    )
                ):
                    continue

                # Calibrate confidence score
                if score >= 0.85:
                    confidence = DetectionConfidence.HIGH
                elif score >= 0.65:
                    confidence = DetectionConfidence.MEDIUM
                else:
                    confidence = DetectionConfidence.LOW

                ctx = ContextAnalyzer.extract_window(text, start, end)

                span_key = (category, start, end)
                existing = best_by_span.get(span_key)
                if existing is not None and existing[0] >= score:
                    continue

                best_by_span[span_key] = (
                    score,
                    PIIEntity(
                        id=str(uuid.uuid4()),
                        category=category,
                        original_text=matched_text,
                        start_char=start,
                        end_char=end,
                        confidence=confidence,
                        context=ctx,
                        page_or_section=page_or_section,
                        selected=True,
                        is_manual=False,
                        validation_details=f"GLiNER bi-encoder span (score: {score:.2f})",
                        block_index=block_idx,
                        source_engines=["gliner"],
                    ),
                )

            all_entities.extend(ent for _sc, ent in best_by_span.values())

        return all_entities


def describe_gliner_availability(detector: Any = None) -> Dict[str, Any]:
    """Returns a structured, PII-free summary of GLiNER availability for diagnostics."""
    if not AppConfig.ENABLE_GLINER:
        return {
            "status": GLiNERAvailabilityStatus.DISABLED.value,
            "is_ready": False,
            "model_name": AppConfig.GLINER_MODEL,
            "revision": AppConfig.GLINER_MODEL_REVISION,
            "device": "cpu",
            "detail": "disabled_by_config",
        }
    sem = getattr(detector, "semantic_detector", detector)
    if sem is not None and hasattr(sem, "status_report"):
        return sem.status_report()
    return {
        "status": GLiNERAvailabilityStatus.WEIGHTS_MISSING.value,
        "is_ready": bool(getattr(sem, "is_ready", False)),
        "model_name": AppConfig.GLINER_MODEL,
        "revision": AppConfig.GLINER_MODEL_REVISION,
        "device": "cpu",
        "detail": "detector_unavailable",
    }
