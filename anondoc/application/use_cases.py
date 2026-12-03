"""
Application use cases orchestrating storage, the isolated worker and PII detection.

Authorization is enforced by the API layer before any use case receives a job.
Logs contain only operational data (job id, operation, outcome, error code).
"""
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
            ent.page_or_section,
            ent.category.value,
            re.sub(r"\s+", " ", ent.original_text).strip().lower(),
            ent.start_char,
            ent.end_char,
        )
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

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
            )
            job_manager.create_job(job)
        except (WorkerError, DocumentRejected) as exc:
            self.storage.cleanup_job(job_id)
            security_log.warning("event=upload_rejected job=%s code=%s", job_id, exc.code)
            raise
        except Exception:
            self.storage.cleanup_job(job_id)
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
    def analyze_document(self, job: DocumentJob) -> AnalysisResponseDTO:
        if job.status not in (JobStatus.UPLOADED, JobStatus.ANALYZED):
            raise JobStateError("El trabajo no admite análisis en su estado actual.")
        if not job_manager.begin_operation(job):
            raise JobBusy()
        started = time.monotonic()
        try:
            job.status = JobStatus.ANALYZING
            try:
                extract_req = {
                    "op": "extract",
                    "fmt": job.format.value,
                    "path": job.original_path,
                    "size": job.file_size_bytes,
                }
                if job.format == DocumentFormat.PDF:
                    extract_req["ocr"] = AppConfig.ocr_settings()
                resp = run_worker(
                    extract_req,
                    cwd=str(self.storage.get_job_dir(job.job_id)),
                )
            except WorkerError as exc:
                job.status = JobStatus.UPLOADED
                security_log.warning("event=analysis_failed job=%s code=%s", job.job_id, exc.code)
                raise
            raw_entities = self.detector.detect_entities(resp["blocks"])
            entities = enrich_entities_with_ocr_metadata(
                raw_entities,
                resp["blocks"],
                confidence_threshold=AppConfig.OCR_CONFIDENCE_THRESHOLD,
            )
            job.entities = entities[: AppConfig.MAX_ENTITIES_PER_JOB]
            job.ocr_summary = resp.get("ocr_summary") if job.format == DocumentFormat.PDF else None
            job.has_unredactable_scanned_pages = bool(
                job.ocr_summary and job.ocr_summary.get("visual_redaction_blocked")
            )
            base_limits = list(resp.get("limitations", job.limitations))
            job.analysis_partial = bool(getattr(self.detector, "last_analysis_was_partial", False))
            job.partial_reason = getattr(self.detector, "last_partial_reason", None) if job.analysis_partial else None
            if job.analysis_partial:
                partial_warn = (
                    "ANÁLISIS PARCIAL: El motor semántico local (GLiNER) no estuvo disponible. "
                    "La detección se realizó exclusivamente mediante reglas deterministas "
                    "(posibles falsos negativos en nombres propios y datos contextuales)."
                )
                if partial_warn not in base_limits:
                    base_limits.append(partial_warn)
            job.limitations = base_limits
            job.status = JobStatus.ANALYZED
            job_manager.update_job(job)
            ops_log.info("op=analyze job=%s result=ok entities=%d duration_ms=%d",
                         job.job_id, len(job.entities), (time.monotonic() - started) * 1000)
            return self.analysis_summary(job)
        finally:
            if job.status == JobStatus.ANALYZING:
                job.status = JobStatus.UPLOADED
            job_manager.end_operation(job)

    def update_detections(self, job: DocumentJob, request: UpdateDetectionsRequestDTO) -> AnalysisResponseDTO:
        if job.status != JobStatus.ANALYZED:
            raise JobStateError("El trabajo no admite cambios en su estado actual.")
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

    # ------------------------------------------------------------------ anonymization
    def anonymize_document(self, job: DocumentJob, request: AnonymizeRequestDTO) -> AnonymizeResponseDTO:
        if job.status != JobStatus.ANALYZED:
            raise JobStateError("El documento debe analizarse antes de anonimizarse.")
        if job.has_unredactable_scanned_pages:
            scanned = (job.ocr_summary or {}).get("scanned_or_visual_pages") or []
            pages_desc = f" (páginas {', '.join(str(p) for p in scanned)})" if scanned else ""
            security_log.warning("event=anonymize_blocked_scanned_pdf job=%s", job.job_id)
            raise VisualRedactionUnsupported(
                f"Este documento contiene páginas escaneadas o basadas en imágenes{pages_desc}. "
                "La anonimización visual irreversible sobre imágenes aún no está disponible en esta fase; "
                "por seguridad, AnonDoc impide generar un resultado que podría conservar datos personales visibles."
            )
        if not job_manager.begin_operation(job):
            raise JobBusy()
        started = time.monotonic()
        out_path = self.storage.output_path(job.job_id, ".pdf" if job.format == DocumentFormat.PDF else ".docx")
        try:
            job.status = JobStatus.ANONYMIZING
            try:
                resp = run_worker(
                    {
                        "op": "anonymize",
                        "fmt": job.format.value,
                        "path": job.original_path,
                        "size": job.file_size_bytes,
                        "output": out_path,
                        "strategy": request.strategy.value,
                        "placeholder": request.custom_placeholder,
                        "entities": [
                            {
                                "id": e.id,
                                "category": e.category.value,
                                "original_text": e.original_text,
                                "selected": e.selected,
                                "content_origin": e.content_origin,
                            }
                            for e in job.entities
                        ],
                    },
                    cwd=str(self.storage.get_job_dir(job.job_id)),
                )
            except WorkerError as exc:
                self.storage.remove_file(out_path)
                job.status = JobStatus.ANALYZED
                security_log.warning("event=anonymize_failed job=%s code=%s", job.job_id, exc.code)
                raise

            if not resp.get("verification_passed"):
                self.storage.remove_file(out_path)
                job.status = JobStatus.ANALYZED
                security_log.warning("event=verification_failed job=%s", job.job_id)
                raise VerificationFailed("; ".join(resp.get("warnings", [])))

            selected_count = sum(1 for e in job.entities if e.selected)
            job.anonymized_path = out_path
            job.status = JobStatus.COMPLETED
            job.strategy = request.strategy
            job.warnings = resp.get("warnings", [])
            job.stats = {
                "total_selected": selected_count,
                "verification_passed": True,
                "strategy": request.strategy.value,
            }
            # Data minimization: the original and the detected values are not kept after success.
            self.storage.remove_file(job.original_path)
            job.original_path = ""
            job.entities = []
            job.pseudonym_map.clear()
            job_manager.update_job(job)
            ops_log.info("op=anonymize job=%s result=ok duration_ms=%d", job.job_id, (time.monotonic() - started) * 1000)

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
            )
        finally:
            if job.status == JobStatus.ANONYMIZING:
                self.storage.remove_file(out_path)
                job.status = JobStatus.ANALYZED
            job_manager.end_operation(job)

    def get_download_path(self, job: DocumentJob) -> Tuple[str, str, str]:
        """Returns (file_path, download_name, media_type)."""
        if job.status != JobStatus.COMPLETED or not job.anonymized_path or not Path(job.anonymized_path).exists():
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
            ocr_summary=OCRDocumentSummaryDTO(**job.ocr_summary) if job.ocr_summary else None,
            visual_redaction_blocked=job.has_unredactable_scanned_pages,
        )

    def purge_expired(self) -> int:
        for job_id in job_manager.pop_expired():
            self.storage.cleanup_job(job_id)
        return self.storage.purge_expired_jobs()

    def health_check(self) -> HealthResponseDTO:
        return HealthResponseDTO(
            status="healthy",
            version=AppConfig.VERSION,
            active_jobs=job_manager.count_active(),
            max_file_size_bytes=AppConfig.MAX_FILE_SIZE_BYTES,
            allowed_extensions=sorted(AppConfig.ALLOWED_EXTENSIONS),
            semantic_engine_enabled=AppConfig.ENABLE_GLINER,
            ocr_enabled=AppConfig.ENABLE_OCR,
        )
