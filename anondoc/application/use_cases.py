"""
Application use cases orchestrating storage, the isolated worker and PII detection.

Authorization is enforced by the API layer before any use case receives a job.
Logs contain only operational data (job id, operation, outcome, error code).
"""
import concurrent.futures
import logging
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from anondoc.application.dtos import (
    AnalysisResponseDTO,
    AnonymizeRequestDTO,
    AnonymizeResponseDTO,
    DocumentUploadResponseDTO,
    HealthResponseDTO,
    OCRDocumentSummaryDTO,
    PIIEntityDTO,
    UpdateDetectionsRequestDTO,
)
from anondoc.application.job_manager import issue_credentials, job_manager
from anondoc.config import AppConfig
from anondoc.domain.entities import (
    ContentOrigin,
    DetectionConfidence,
    DocumentFormat,
    DocumentJob,
    JobStatus,
    PIIEntity,
)
from anondoc.domain.interfaces import IPIIDetector, IStorageService
from anondoc.infrastructure.detection.pii_detector import HybridPIIDetector
from anondoc.infrastructure.sandbox.runner import WorkerError, run_worker
from anondoc.infrastructure.security.inspector import DocumentRejected, detect_format
from anondoc.infrastructure.storage.temp_storage import SecureStorageService

security_log = logging.getLogger("anondoc.security")
ops_log = logging.getLogger("anondoc.ops")

MEDIA_TYPES = {
    DocumentFormat.PDF: "application/pdf",
    DocumentFormat.DOCX: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


class JobBusy(Exception):
    """Another operation is already running on the same job."""


class JobStateError(Exception):
    """The job is not in a state that allows the requested operation."""


class VerificationFailed(Exception):
    """Post-anonymization verification failed; no document is delivered."""


class VisualRedactionUnsupported(Exception):
    """Phase 1 fail-closed guard: scanned/image PDF pages cannot yet be visually redacted."""


def _merge_line_bboxes(matched_regions: List[Dict[str, Any]], page_number: Optional[int]) -> List[Dict[str, Any]]:
    """Merges contiguous pdf_points bounding boxes on the same line into tight PDF rectangles."""
    grouped: Dict[Optional[int], List[Dict[str, Any]]] = {}
    order: List[Optional[int]] = []
    for reg in matched_regions:
        bbox = reg.get("pdf_bbox")
        if not bbox or bbox.get("coord_space") != "pdf_points":
            continue
        lidx = reg.get("line_index")
        if lidx not in grouped:
            order.append(lidx)
            grouped[lidx] = []
        grouped[lidx].append(bbox)

    merged: List[Dict[str, Any]] = []
    for lidx in order:
        boxes = grouped[lidx]
        item = {
            "x0": round(min(float(b["x0"]) for b in boxes), 2),
            "y0": round(min(float(b["y0"]) for b in boxes), 2),
            "x1": round(max(float(b["x1"]) for b in boxes), 2),
            "y1": round(max(float(b["y1"]) for b in boxes), 2),
            "coord_space": "pdf_points",
        }
        if page_number is not None:
            item["page"] = page_number
        merged.append(item)
    return merged


def enrich_entities_with_ocr_metadata(
    entities: List[PIIEntity],
    blocks: List[Dict[str, Any]],
    confidence_threshold: float = 0.65,
) -> List[PIIEntity]:
    """
    Attaches content origin ('native_text' or 'ocr'), PDF-space bounding boxes,
    OCR confidence and manual-review flags to detected entities without modifying
    HybridPIIDetector or GLiNER detection rules, and prevents duplicate entities.
    """
    blocks_by_page: Dict[str, Dict[str, Any]] = {}
    for blk in blocks:
        key = str(blk.get("page_or_section", "1"))
        blocks_by_page[key] = blk

    enriched: List[PIIEntity] = []
    seen_keys = set()

    for ent in entities:
        dedup_key = (
            ent.block_index,
            ent.page_or_section,
            ent.category.value,
            re.sub(r"\s+", " ", ent.original_text).strip().lower(),
            ent.start_char,
            ent.end_char,
        )
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        if ent.block_index is not None and 0 <= ent.block_index < len(blocks):
            blk = blocks[ent.block_index]
        else:
            blk = blocks_by_page.get(str(ent.page_or_section))
        meta = (blk.get("metadata") or {}) if blk else {}
        regions = meta.get("regions") or []
        page_num = meta.get("page_number")

        matched_regions = [
            r for r in regions
            if r.get("char_start", 0) < ent.end_char and r.get("char_end", 0) > ent.start_char
        ]

        if matched_regions:
            has_ocr_region = any(r.get("origin") == ContentOrigin.OCR.value for r in matched_regions)
            origin = ContentOrigin.OCR.value if has_ocr_region else ContentOrigin.NATIVE_TEXT.value
            ent.bounding_boxes = _merge_line_bboxes(matched_regions, page_num)
        else:
            origin = str(meta.get("content_origin", ContentOrigin.NATIVE_TEXT.value))

        ent.content_origin = origin

        if origin == ContentOrigin.OCR.value:
            ocr_confs = [
                float(r["confidence"])
                for r in matched_regions
                if r.get("origin") == ContentOrigin.OCR.value and r.get("confidence") is not None
            ]
            if ocr_confs:
                avg_ocr_conf: Optional[float] = sum(ocr_confs) / len(ocr_confs)
            elif meta.get("ocr_average_confidence") is not None:
                avg_ocr_conf = float(meta["ocr_average_confidence"])
            else:
                avg_ocr_conf = None

            ent.ocr_confidence = round(avg_ocr_conf, 4) if avg_ocr_conf is not None else None
            is_low_ocr = bool(
                meta.get("ocr_low_confidence")
                or (avg_ocr_conf is not None and avg_ocr_conf < confidence_threshold)
            )
            base_details = ent.validation_details or "Detección sobre texto OCR"

            if is_low_ocr:
                # Never present low-confidence OCR detections as verified high-confidence findings.
                ent.confidence = DetectionConfidence.LOW
                ent.requires_manual_review = True
                pct = f" ({int(round(avg_ocr_conf * 100))}%)" if avg_ocr_conf is not None else ""
                if "baja confianza" not in base_details.lower():
                    ent.validation_details = f"{base_details} · OCR baja confianza{pct} (revisión manual requerida)"
            elif avg_ocr_conf is not None:
                pct = int(round(avg_ocr_conf * 100))
                if avg_ocr_conf < 0.80:
                    ent.requires_manual_review = True
                if "ocr" not in base_details.lower():
                    ent.validation_details = f"{base_details} · Origen OCR ({pct}%)"
            else:
                ent.requires_manual_review = True
                if "ocr" not in base_details.lower():
                    ent.validation_details = f"{base_details} · Origen capa OCR previa (revisión recomendada)"

        enriched.append(ent)

    # Cross-occurrence bbox propagation across OCR blocks (mirrors digital PDFEngine's
    # all-pages search for every selected entity, preventing unmasked duplicate occurrences).
    ocr_blocks = [
        blk for blk in blocks
        if (blk.get("metadata") or {}).get("regions")
        and (
            (blk.get("metadata") or {}).get("content_origin") == ContentOrigin.OCR.value
            or (blk.get("metadata") or {}).get("is_scanned")
        )
    ]
    if ocr_blocks:
        for ent in enriched:
            orig_clean = re.sub(r"\s+", " ", ent.original_text or "").strip()
            if len(orig_clean) < 3:
                continue
            token_expr = r"\s+".join(re.escape(tok) for tok in orig_clean.split())
            if len(orig_clean) < 5 and orig_clean.isalpha():
                patterns = [re.compile(rf"(?<!\w){token_expr}(?!\w)", re.IGNORECASE)]
            else:
                patterns = [re.compile(token_expr, re.IGNORECASE)]
            # Mirror VisualRedactionVerifier's digit check for IDs/phones/cards/accounts formatted with
            # different separators (e.g. "098-765-4321" vs "098 765 4321" vs "0987654321").
            orig_digits = re.sub(r"\D", "", orig_clean)
            if len(orig_digits) >= 7:
                patterns.append(
                    re.compile(r"[\s.\-/()+]*".join(orig_digits))
                )
            existing_keys = {
                (b.get("page"), b.get("x0"), b.get("y0"), b.get("x1"), b.get("y1"))
                for b in ent.bounding_boxes
            }
            for blk in ocr_blocks:
                blk_text = blk.get("text") or ""
                meta = blk.get("metadata") or {}
                regions = meta.get("regions") or []
                pnum = meta.get("page_number")
                for pat in patterns:
                    for m in pat.finditer(blk_text):
                        m_regs = [
                            r for r in regions
                            if r.get("char_start", 0) < m.end() and r.get("char_end", 0) > m.start()
                        ]
                        for box in _merge_line_bboxes(m_regs, pnum):
                            key = (box.get("page"), box.get("x0"), box.get("y0"), box.get("x1"), box.get("y1"))
                            if key not in existing_keys:
                                existing_keys.add(key)
                                ent.bounding_boxes.append(box)

    return enriched


def display_name(filename: str) -> str:
    """Display-only name: basename, no control characters, bounded length. Never used as a path."""
    base = re.split(r"[\\/]", filename or "")[-1]
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip()
    return (base or "documento")[:100]


class DocumentUseCases:
    def __init__(
        self,
        storage: IStorageService = None,
        detector: IPIIDetector = None,
    ):
        self.storage = storage if storage is not None else SecureStorageService()
        self.detector = detector if detector is not None else HybridPIIDetector()
        self._async_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, int(AppConfig.MAX_CONCURRENT_JOBS)),
            thread_name_prefix="anondoc_async_analyze",
        )

    # ------------------------------------------------------------------ upload
    def upload_document(self, filename: str, content: bytes) -> DocumentUploadResponseDTO:
        if len(content) == 0:
            raise DocumentRejected("empty_file", "El archivo está vacío.")
        if len(content) > AppConfig.MAX_FILE_SIZE_BYTES:
            raise DocumentRejected("file_too_large", f"El archivo excede el tamaño máximo permitido ({AppConfig.MAX_FILE_SIZE_BYTES // (1024 * 1024)} MB).")

        fmt = detect_format(content[:8])
        ext = ".pdf" if fmt == "pdf" else ".docx"
        declared = Path(display_name(filename)).suffix.lower()
        if declared != ext:
            raise DocumentRejected("extension_mismatch", "La extensión no coincide con el contenido real del archivo.")
        doc_format = DocumentFormat.PDF if fmt == "pdf" else DocumentFormat.DOCX

        job_id, token, token_hash = issue_credentials()
        saved_path = self.storage.save_upload(job_id=job_id, extension=ext, content=content)
        started = time.monotonic()
        try:
            info = run_worker(
                {"op": "inspect", "fmt": fmt, "path": saved_path, "size": len(content)},
                cwd=str(self.storage.get_job_dir(job_id)),
            )
            job = DocumentJob(
                job_id=job_id,
                filename=display_name(filename),
                format=doc_format,
                file_size_bytes=len(content),
                original_path=saved_path,
                status=JobStatus.UPLOADED,
                access_token_hash=token_hash,
                limitations=info.get("limitations", []),
                page_count=int(info.get("pages", 0) or 0),
            )
            job_manager.create_job(job)
        except (WorkerError, DocumentRejected) as exc:
            self.storage.cleanup_job(job_id)
            exc.job_id = job_id
            raise
        except Exception as exc:
            self.storage.cleanup_job(job_id)
            exc.job_id = job_id
            raise
        ops_log.info("op=upload job=%s result=ok duration_ms=%d", job_id, (time.monotonic() - started) * 1000)

        return DocumentUploadResponseDTO(
            job_id=job_id,
            filename=job.filename,
            format=doc_format,
            file_size_bytes=len(content),
            status=JobStatus.UPLOADED,
            message="Documento cargado e inspeccionado.",
            access_token=token,
        )

    # ------------------------------------------------------------------ analysis
    def _extract_with_worker(self, job: DocumentJob, started: float) -> Dict[str, Any]:
        """
        Runs document extraction in the isolated worker.
        For large PDFs (> OCR_BATCH_PAGES), executes bounded sequential page batches
        so every worker invocation stays within per-worker timeout/CPU/output/RAM caps
        while enforcing a strict document-level wall-clock budget (MAX_ANALYSIS_TIMEOUT_SECONDS).
        """
        cwd = str(self.storage.get_job_dir(job.job_id))
        batch_size = max(1, int(AppConfig.OCR_BATCH_PAGES))

        if job.format != DocumentFormat.PDF or job.page_count <= batch_size:
            extract_req: Dict[str, Any] = {
                "op": "extract",
                "fmt": job.format.value,
                "path": job.original_path,
                "size": job.file_size_bytes,
            }
            if job.format == DocumentFormat.PDF:
                extract_req["ocr"] = AppConfig.ocr_settings()
            return run_worker(extract_req, cwd=cwd)

        from anondoc.infrastructure.engines.pdf_engine import PDFEngine

        all_blocks: List[Dict[str, Any]] = []
        batch_summaries: List[Dict[str, Any]] = []
        static_limits: List[str] = []
        ocr_cfg = AppConfig.ocr_settings()
        max_total_timeout = float(AppConfig.MAX_ANALYSIS_TIMEOUT_SECONDS)

        for page_start in range(0, job.page_count, batch_size):
            if (time.monotonic() - started) > max_total_timeout:
                raise WorkerError(
                    "timeout",
                    "El análisis del documento excedió el tiempo máximo global permitido.",
                )
            page_end = min(job.page_count, page_start + batch_size)
            batch_resp = run_worker(
                {
                    "op": "extract",
                    "fmt": "pdf",
                    "path": job.original_path,
                    "size": job.file_size_bytes,
                    "ocr": ocr_cfg,
                    "page_start": page_start,
                    "page_end": page_end,
                },
                cwd=cwd,
            )
            all_blocks.extend(batch_resp.get("blocks") or [])
            if batch_resp.get("ocr_summary"):
                batch_summaries.append(batch_resp["ocr_summary"])
            if not static_limits:
                # Preserve non-OCR PDF structural warnings (attachments, forms) from inspector.
                for lim in batch_resp.get("limitations") or []:
                    if (
                        "adjuntos" in lim
                        or "formularios" in lim
                    ) and lim not in static_limits:
                        static_limits.append(lim)

        merged_summary, merged_ocr_limits = PDFEngine.merge_ocr_summaries(batch_summaries)
        combined_limits = list(static_limits)
        for lim in merged_ocr_limits:
            if lim not in combined_limits:
                combined_limits.append(lim)

        return {
            "ok": True,
            "blocks": all_blocks,
            "ocr_summary": merged_summary,
            "limitations": combined_limits,
            "pages": job.page_count,
        }

    def _set_analysis_stage(self, job: DocumentJob, stage: str) -> None:
        job.analysis_stage = stage
        job_manager.touch_job(job)

    def _run_analysis_locked(self, job: DocumentJob, started: float, *, async_mode: bool = False) -> AnalysisResponseDTO:
        try:
            job.status = JobStatus.ANALYZING
            job.analysis_outcome = "running"
            job.analysis_error = None
            self._set_analysis_stage(job, "extracting")
            try:
                resp = self._extract_with_worker(job, started)
            except WorkerError as exc:
                job.analysis_stage = "failed"
                job.analysis_outcome = "failed"
                job.analysis_error = exc.message
                job.status = JobStatus.FAILED if async_mode else JobStatus.UPLOADED
                job_manager.update_job(job)
                security_log.warning("event=analysis_failed job=%s code=%s", job.job_id, exc.code)
                raise

            stage_state = getattr(self.detector, "_state", None)
            if stage_state is not None:
                stage_state.stage_callback = lambda st: self._set_analysis_stage(job, st)
            else:
                self._set_analysis_stage(job, "detecting_deterministic")
            try:
                raw_entities = self.detector.detect_entities(resp["blocks"])
            finally:
                if stage_state is not None and hasattr(stage_state, "stage_callback"):
                    stage_state.stage_callback = None

            entities = enrich_entities_with_ocr_metadata(
                raw_entities,
                resp["blocks"],
                confidence_threshold=AppConfig.OCR_CONFIDENCE_THRESHOLD,
            )
            job.entities = entities[: AppConfig.MAX_ENTITIES_PER_JOB]
            job.ocr_summary = resp.get("ocr_summary") if job.format == DocumentFormat.PDF else None
            job.requires_visual_redaction = bool(
                job.ocr_summary and job.ocr_summary.get("requires_visual_redaction")
            )
            job.review_required_reasons = list(
                (job.ocr_summary or {}).get("review_required_reasons") or []
            )
            job.has_unredactable_scanned_pages = bool(
                job.ocr_summary and job.ocr_summary.get("visual_redaction_blocked")
            )
            base_limits = list(resp.get("limitations", job.limitations))
            exec_status = getattr(self.detector, "last_execution_status", None)
            if exec_status is not None:
                active_engines = list(getattr(exec_status, "active_engines", []) or ["deterministic"])
                degraded_engines = list(getattr(exec_status, "degraded_engines", []) or [])
                detection_degraded = [eng for eng in degraded_engines if eng != "ollama"]
                ollama_degraded = "ollama" in degraded_engines
                job.active_engines = active_engines
                job.degraded_engines = degraded_engines
                # Ollama is strictly optional contextual refinement: if deterministic (and GLiNER
                # when enabled) succeeded with zero lost detections, the analysis is NOT partial.
                job.analysis_partial = bool(detection_degraded)
                job.partial_reason = exec_status.reason if job.analysis_partial else None
            else:
                job.active_engines = ["deterministic"]
                job.degraded_engines = []
                job.analysis_partial = bool(getattr(self.detector, "last_analysis_was_partial", False))
                job.partial_reason = getattr(self.detector, "last_partial_reason", None) if job.analysis_partial else None
                ollama_degraded = False

            if job.analysis_partial:
                partial_warn = (
                    "ANÁLISIS PARCIAL: El motor semántico local no estuvo disponible. "
                    "La detección se realizó exclusivamente mediante reglas deterministas "
                    "(posibles falsos negativos en nombres propios y datos contextuales)."
                )
                if partial_warn not in base_limits:
                    base_limits.append(partial_warn)

            if ollama_degraded:
                ollama_notice = (
                    "DESAMBIGUACIÓN CONTEXTUAL NO DISPONIBLE: Ollama no estuvo disponible o no completó "
                    "el análisis contextual. El análisis continuó con los motores activos y se conservaron "
                    "intactas todas las detecciones."
                )
                if ollama_notice not in base_limits:
                    base_limits.append(ollama_notice)
            job.limitations = base_limits
            if job.analysis_partial:
                outcome = "partial"
            elif job.degraded_engines:
                outcome = "degraded"
            else:
                outcome = "complete"
            job.analysis_outcome = outcome
            job.analysis_stage = "completed"
            job.analysis_error = None
            job.status = JobStatus.REVIEW_REQUIRED if job.has_unredactable_scanned_pages else JobStatus.ANALYZED
            job_manager.update_job(job)
            ops_log.info(
                "op=analyze job=%s result=%s entities=%d active_engines=%s degraded_engines=%s duration_ms=%d",
                job.job_id,
                "ok" if outcome == "complete" else outcome,
                len(job.entities),
                ",".join(job.active_engines) or "none",
                ",".join(job.degraded_engines) or "none",
                (time.monotonic() - started) * 1000,
            )
            return self.analysis_summary(job)
        except WorkerError:
            raise
        except Exception as exc:
            job.analysis_stage = "failed"
            job.analysis_outcome = "failed"
            job.analysis_error = f"Error interno durante el análisis ({type(exc).__name__})."
            if async_mode:
                job.status = JobStatus.FAILED
            job_manager.update_job(job)
            security_log.warning("event=analysis_failed job=%s error=%s", job.job_id, type(exc).__name__)
            raise
        finally:
            if job.status == JobStatus.ANALYZING:
                job.status = JobStatus.FAILED if async_mode else JobStatus.UPLOADED
            job_manager.end_operation(job)

    def analyze_document(self, job: DocumentJob) -> AnalysisResponseDTO:
        if job.status not in (JobStatus.UPLOADED, JobStatus.ANALYZED, JobStatus.REVIEW_REQUIRED, JobStatus.FAILED):
            raise JobStateError("El trabajo no admite análisis en su estado actual.")
        if not job_manager.begin_operation(job):
            raise JobBusy()
        return self._run_analysis_locked(job, time.monotonic(), async_mode=False)

    def start_analysis_async(self, job: DocumentJob) -> AnalysisResponseDTO:
        """Initiates document analysis in a background worker thread without holding an HTTP socket open."""
        if job.status not in (JobStatus.UPLOADED, JobStatus.ANALYZED, JobStatus.REVIEW_REQUIRED, JobStatus.FAILED):
            raise JobStateError("El trabajo no admite análisis en su estado actual.")
        if not job_manager.begin_operation(job):
            raise JobBusy()
        started = time.monotonic()
        job.status = JobStatus.ANALYZING
        job.analysis_stage = "queued"
        job.analysis_outcome = "running"
        job.analysis_error = None
        job_manager.update_job(job)

        def _bg_worker():
            try:
                self._run_analysis_locked(job, started, async_mode=True)
            except Exception as exc:  # noqa: BLE001 - background thread boundary
                security_log.warning(
                    "event=analysis_background_worker_failed job=%s error=%s",
                    job.job_id,
                    type(exc).__name__,
                )

        try:
            self._async_executor.submit(_bg_worker)
        except Exception:
            job.status = JobStatus.UPLOADED
            job.analysis_stage = "failed"
            job.analysis_outcome = "failed"
            job_manager.end_operation(job)
            raise
        return self.analysis_summary(job)

    def update_detections(self, job: DocumentJob, request: UpdateDetectionsRequestDTO) -> AnalysisResponseDTO:
        if job.status not in (JobStatus.ANALYZED, JobStatus.REVIEW_REQUIRED):
            raise JobStateError("El trabajo no admite cambios en su estado actual.")
        if not job_manager.begin_operation(job):
            raise JobBusy()
        try:
            existing = {e.id: e for e in job.entities}
            updated: List[PIIEntity] = []
            used_ids = set()

            for item in request.entities:
                if item.id and item.id in existing and item.id not in used_ids:
                    ent = existing[item.id]
                    ent.selected = item.selected
                    ent.category = item.category
                    updated.append(ent)
                    used_ids.add(ent.id)
                elif item.original_text.strip():
                    new_id = item.id if item.id and item.id not in existing and item.id not in used_ids else str(uuid.uuid4())
                    used_ids.add(new_id)
                    updated.append(PIIEntity(
                        id=new_id,
                        category=item.category,
                        original_text=item.original_text,
                        start_char=0,
                        end_char=len(item.original_text),
                        confidence=DetectionConfidence.HIGH,
                        context="Entidad agregada manualmente por el usuario",
                        page_or_section=item.page_or_section,
                        selected=item.selected,
                        is_manual=True,
                        validation_details="Validación manual de usuario",
                    ))

            job.entities = updated[: AppConfig.MAX_ENTITIES_PER_JOB]
            job_manager.update_job(job)
            return self.analysis_summary(job)
        finally:
            job_manager.end_operation(job)

    # ------------------------------------------------------------------ anonymization
    def _anonymize_with_worker(
        self,
        job: DocumentJob,
        request: AnonymizeRequestDTO,
        out_path: str,
        started: float,
    ) -> Dict[str, Any]:
        """
        Runs anonymization & independent verification inside the isolated worker.
        For large scanned/mixed PDFs (> VISUAL_REDACTION_BATCH_PAGES), executes bounded
        sequential page batches (each redacted + independently verified by pixel & OCR),
        then assembles the verified batches into the final scrubbed PDF inside a worker.
        Always cleans up all intermediate batch PDFs in finally (fail-closed).
        """
        cwd_path = self.storage.get_job_dir(job.job_id)
        cwd = str(cwd_path)
        serialized_entities = [
            {
                "id": e.id,
                "category": e.category.value,
                "original_text": e.original_text,
                "selected": e.selected,
                "page_or_section": e.page_or_section,
                "is_manual": e.is_manual,
                "content_origin": e.content_origin,
                "bounding_boxes": e.bounding_boxes,
            }
            for e in job.entities
        ]
        batch_size = max(1, int(AppConfig.VISUAL_REDACTION_BATCH_PAGES))

        if (
            job.format != DocumentFormat.PDF
            or not job.requires_visual_redaction
            or job.page_count <= batch_size
        ):
            worker_req: Dict[str, Any] = {
                "op": "anonymize",
                "fmt": job.format.value,
                "path": job.original_path,
                "size": job.file_size_bytes,
                "output": out_path,
                "strategy": request.strategy.value,
                "placeholder": request.custom_placeholder,
                "entities": serialized_entities,
            }
            if job.format == DocumentFormat.PDF:
                worker_req["ocr"] = AppConfig.ocr_settings()
            return run_worker(worker_req, cwd=cwd)

        ocr_cfg = AppConfig.ocr_settings()
        max_total_timeout = float(AppConfig.MAX_ANONYMIZE_TIMEOUT_SECONDS)
        batch_paths: List[str] = []
        visual_pages: List[int] = []
        combined_warnings: List[str] = []
        agg_details: Dict[str, Any] = {
            "structural_passed": True,
            "pixel_mask_passed": True,
            "ocr_verification_passed": True,
            "pages_verified": 0,
            "regions_pixel_verified": 0,
            "batches_processed": 0,
        }

        try:
            for batch_idx, page_start in enumerate(range(0, job.page_count, batch_size)):
                if (time.monotonic() - started) > max_total_timeout:
                    raise WorkerError(
                        "timeout",
                        "La anonimización visual del documento excedió el tiempo máximo global permitido.",
                    )
                page_end = min(job.page_count, page_start + batch_size)
                batch_file = str(cwd_path / f"batch_{batch_idx}.pdf")
                batch_paths.append(batch_file)

                batch_resp = run_worker(
                    {
                        "op": "anonymize",
                        "fmt": "pdf",
                        "path": job.original_path,
                        "size": job.file_size_bytes,
                        "output": batch_file,
                        "strategy": request.strategy.value,
                        "placeholder": request.custom_placeholder,
                        "entities": serialized_entities,
                        "ocr": ocr_cfg,
                        "page_start": page_start,
                        "page_end": page_end,
                    },
                    cwd=cwd,
                )
                for w in batch_resp.get("warnings") or []:
                    if w not in combined_warnings:
                        combined_warnings.append(w)

                b_details = batch_resp.get("verification_details") or {}
                agg_details["structural_passed"] = agg_details["structural_passed"] and bool(
                    b_details.get("structural_passed", True)
                )
                agg_details["pixel_mask_passed"] = agg_details["pixel_mask_passed"] and bool(
                    b_details.get("pixel_mask_passed", True)
                )
                agg_details["ocr_verification_passed"] = agg_details["ocr_verification_passed"] and bool(
                    b_details.get("ocr_verification_passed", True)
                )
                agg_details["pages_verified"] += int(b_details.get("pages_verified", 0))
                agg_details["regions_pixel_verified"] += int(b_details.get("regions_pixel_verified", 0))
                agg_details["batches_processed"] += 1
                visual_pages.extend(batch_resp.get("visually_redacted_pages") or [])

                if not batch_resp.get("verification_passed"):
                    return {
                        "ok": True,
                        "verification_passed": False,
                        "warnings": combined_warnings,
                        "visual_redaction_applied": True,
                        "visually_redacted_pages": sorted(set(visual_pages)),
                        "verification_details": agg_details,
                    }

            if (time.monotonic() - started) > max_total_timeout:
                raise WorkerError(
                    "timeout",
                    "La anonimización visual del documento excedió el tiempo máximo global permitido.",
                )

            assemble_resp = run_worker(
                {
                    "op": "assemble_pdf",
                    "batch_paths": batch_paths,
                    "output": out_path,
                    "expected_pages": job.page_count,
                    "visual_pages": sorted(set(visual_pages)),
                    "entities": serialized_entities,
                },
                cwd=cwd,
            )
            for w in assemble_resp.get("warnings") or []:
                if w not in combined_warnings:
                    combined_warnings.append(w)

            final_passed = bool(assemble_resp.get("verification_passed"))
            if not final_passed:
                agg_details["structural_passed"] = False

            return {
                "ok": True,
                "verification_passed": final_passed,
                "warnings": combined_warnings,
                "visual_redaction_applied": True,
                "visually_redacted_pages": sorted(set(visual_pages)),
                "verification_details": agg_details,
            }
        finally:
            for bp in batch_paths:
                self.storage.remove_file(bp)
                bp_path = Path(bp)
                self.storage.remove_file(str(bp_path.with_name(f".{bp_path.name}.tmp")))

    def anonymize_document(self, job: DocumentJob, request: AnonymizeRequestDTO) -> AnonymizeResponseDTO:
        if job.status not in (JobStatus.ANALYZED, JobStatus.REVIEW_REQUIRED):
            raise JobStateError("El documento debe analizarse antes de anonimizarse.")
        if job.has_unredactable_scanned_pages or job.status == JobStatus.REVIEW_REQUIRED:
            reasons_txt = " ".join(job.review_required_reasons) if job.review_required_reasons else (
                "El documento presenta páginas escaneadas que requieren revisión manual previa."
            )
            security_log.warning("event=anonymize_blocked_review_required job=%s", job.job_id)
            raise VisualRedactionUnsupported(
                f"Anonimización bloqueada por seguridad (revisión manual requerida): {reasons_txt}"
            )
        if not job_manager.begin_operation(job):
            raise JobBusy()
        started = time.monotonic()
        out_path = self.storage.output_path(job.job_id, ".pdf" if job.format == DocumentFormat.PDF else ".docx")
        try:
            job.status = JobStatus.ANONYMIZING
            try:
                resp = self._anonymize_with_worker(job, request, out_path, started)
            except WorkerError as exc:
                self.storage.remove_file(out_path)
                out_p = Path(out_path)
                self.storage.remove_file(str(out_p.with_name(f".{out_p.name}.tmp")))
                job.status = JobStatus.FAILED
                security_log.warning("event=anonymize_failed job=%s code=%s", job.job_id, exc.code)
                raise

            if not resp.get("verification_passed"):
                self.storage.remove_file(out_path)
                out_p = Path(out_path)
                self.storage.remove_file(str(out_p.with_name(f".{out_p.name}.tmp")))
                job.status = JobStatus.FAILED
                security_log.warning("event=verification_failed job=%s", job.job_id)
                raise VerificationFailed("; ".join(resp.get("warnings", [])))

            selected_count = sum(1 for e in job.entities if e.selected)
            visual_applied = bool(resp.get("visual_redaction_applied", False))
            visual_pages = list(resp.get("visually_redacted_pages") or [])
            verify_details = dict(resp.get("verification_details") or {})

            job.anonymized_path = out_path
            job.status = JobStatus.PARTIAL if job.analysis_partial else JobStatus.COMPLETED
            job.strategy = request.strategy
            job.warnings = resp.get("warnings", [])
            job.stats = {
                "total_selected": selected_count,
                "verification_passed": True,
                "strategy": request.strategy.value,
                "visual_redaction_applied": visual_applied,
                "visually_redacted_pages": visual_pages,
                "verification_details": verify_details,
            }
            # Data minimization: the original and the detected values are not kept after success.
            self.storage.remove_file(job.original_path)
            job.original_path = ""
            job.entities = []
            job.pseudonym_map.clear()
            job_manager.update_job(job)
            ops_log.info("op=anonymize job=%s result=ok visual=%s duration_ms=%d",
                         job.job_id, visual_applied, (time.monotonic() - started) * 1000)

            return AnonymizeResponseDTO(
                job_id=job.job_id,
                status=job.status,
                strategy_used=request.strategy,
                total_anonymized=selected_count,
                download_url=f"/api/v1/documents/{job.job_id}/download",
                warnings=job.warnings,
                stats=job.stats,
                analysis_partial=job.analysis_partial,
                partial_reason=job.partial_reason,
                visual_redaction_applied=visual_applied,
                visually_redacted_pages=visual_pages,
                verification_details=verify_details,
            )
        finally:
            if job.status == JobStatus.ANONYMIZING:
                self.storage.remove_file(out_path)
                out_p = Path(out_path)
                self.storage.remove_file(str(out_p.with_name(f".{out_p.name}.tmp")))
                job.status = JobStatus.ANALYZED
            job_manager.end_operation(job)

    def get_download_path(self, job: DocumentJob) -> Tuple[str, str, str]:
        """Returns (file_path, download_name, media_type)."""
        if job.status not in (JobStatus.COMPLETED, JobStatus.PARTIAL) or not job.anonymized_path or not Path(job.anonymized_path).exists():
            raise FileNotFoundError("Documento anonimizado no disponible.")
        ext = Path(job.anonymized_path).suffix
        return job.anonymized_path, f"anonymized_{job.job_id[:8]}{ext}", MEDIA_TYPES[job.format]

    def delete_job(self, job: DocumentJob) -> bool:
        self.storage.cleanup_job(job.job_id)
        return job_manager.delete_job(job.job_id)

    # ------------------------------------------------------------------ helpers
    def analysis_summary(self, job: DocumentJob) -> AnalysisResponseDTO:
        counts = {c: sum(1 for e in job.entities if e.confidence == c) for c in DetectionConfidence}
        return AnalysisResponseDTO(
            job_id=job.job_id,
            status=job.status,
            total_entities=len(job.entities),
            high_confidence_count=counts[DetectionConfidence.HIGH],
            medium_confidence_count=counts[DetectionConfidence.MEDIUM],
            low_confidence_count=counts[DetectionConfidence.LOW],
            entities=[
                PIIEntityDTO(
                    id=e.id,
                    category=e.category,
                    original_text=e.original_text,
                    confidence=e.confidence,
                    context=e.context,
                    page_or_section=e.page_or_section,
                    selected=e.selected,
                    is_manual=e.is_manual,
                    validation_details=e.validation_details,
                    content_origin=e.content_origin,
                    ocr_confidence=e.ocr_confidence,
                    bounding_boxes=e.bounding_boxes,
                    requires_manual_review=e.requires_manual_review,
                )
                for e in job.entities
            ],
            categories_found=sorted({e.category.value for e in job.entities}),
            limitations=job.limitations,
            analysis_partial=job.analysis_partial,
            partial_reason=job.partial_reason,
            active_engines=list(job.active_engines),
            degraded_engines=list(job.degraded_engines),
            analysis_stage=job.analysis_stage,
            analysis_outcome=job.analysis_outcome,
            analysis_error=job.analysis_error,
            ocr_summary=OCRDocumentSummaryDTO(**job.ocr_summary) if job.ocr_summary else None,
            visual_redaction_blocked=job.has_unredactable_scanned_pages,
            requires_visual_redaction=job.requires_visual_redaction,
            review_required=job.has_unredactable_scanned_pages,
            review_required_reasons=list(job.review_required_reasons),
        )

    def purge_expired(self) -> int:
        for job_id in job_manager.pop_expired():
            self.storage.cleanup_job(job_id)
        return self.storage.purge_expired_jobs()

    def health_check(self) -> HealthResponseDTO:
        semantic_available = bool(
            AppConfig.ENABLE_GLINER and getattr(self.detector, "is_semantic_available", False)
        )
        ollama_configured_ok = bool(
            AppConfig.ENABLE_OLLAMA and getattr(self.detector, "disambiguator", None) is not None
        )
        return HealthResponseDTO(
            status="healthy",
            version=AppConfig.VERSION,
            active_jobs=job_manager.count_active(),
            max_file_size_bytes=AppConfig.MAX_FILE_SIZE_BYTES,
            allowed_extensions=sorted(AppConfig.ALLOWED_EXTENSIONS),
            semantic_engine_enabled=semantic_available,
            ollama_enabled=ollama_configured_ok,
            ocr_enabled=AppConfig.ENABLE_OCR,
        )
