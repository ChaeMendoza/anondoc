"""
Isolated document worker. Executed as a separate, resource-limited process:

    python -s -P -m anondoc.worker

Reads one JSON request from stdin and writes one JSON response to stdout.
It never receives the API's environment, and error responses never contain
document content.
"""
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from anondoc.config import AppConfig
from anondoc.domain.entities import AnonymizationStrategy, ContentOrigin, EntityCategory, PIIEntity
from anondoc.infrastructure.security.inspector import DocumentRejected, inspect_document


def _ensure_in_cwd(raw_path: str) -> Path:
    """Ensures every worker batch/output path resolves strictly inside the job cwd."""
    cwd = Path.cwd().resolve()
    resolved = Path(raw_path).resolve()
    if resolved != cwd and cwd not in resolved.parents:
        raise DocumentRejected("invalid_path", "Ruta de archivo fuera del directorio del trabajo.")
    return resolved


def _deserialize_entities(raw_entities: List[Dict[str, Any]]) -> List[PIIEntity]:
    return [
        PIIEntity(
            id=e["id"],
            category=EntityCategory(e["category"]),
            original_text=e["original_text"],
            selected=bool(e["selected"]),
            page_or_section=str(e.get("page_or_section", "1")),
            is_manual=bool(e.get("is_manual", False)),
            content_origin=e.get("content_origin", ContentOrigin.NATIVE_TEXT.value),
            bounding_boxes=list(e.get("bounding_boxes") or []),
        )
        for e in raw_entities
    ]


def _engine(fmt: str, ocr_config: Optional[Dict[str, Any]] = None):
    if fmt == "pdf":
        from anondoc.infrastructure.engines.pdf_engine import PDFEngine
        return PDFEngine(ocr_config=ocr_config)
    from anondoc.infrastructure.engines.docx_engine import DOCXEngine
    return DOCXEngine()


def handle(req: Dict[str, Any]) -> Dict[str, Any]:
    op = req["op"]
    if op == "assemble_pdf":
        from anondoc.infrastructure.anonymization.visual_redactor import assemble_verified_batches

        batch_paths = [str(_ensure_in_cwd(p)) for p in (req.get("batch_paths") or [])]
        output_path = str(_ensure_in_cwd(req["output"]))
        expected_pages = int(req.get("expected_pages", 0))
        if expected_pages < 1 or expected_pages > AppConfig.MAX_PAGES_LIMIT:
            raise DocumentRejected("invalid_page_count", "Conteo de páginas inválido para ensamblaje.")
        selected = [e for e in _deserialize_entities(req.get("entities") or []) if e.selected and e.original_text.strip()]
        visual_pages = [int(p) for p in (req.get("visual_pages") or [])]
        passed, warnings = assemble_verified_batches(
            batch_paths=batch_paths,
            output_path=output_path,
            expected_pages=expected_pages,
            selected_entities=selected,
            visual_pages=visual_pages,
        )
        return {
            "ok": True,
            "verification_passed": passed,
            "warnings": warnings,
        }

    fmt, path = req["fmt"], req["path"]
    info = inspect_document(path, fmt, int(req["size"]))

    if op == "inspect":
        return {"ok": True, **info}
    if op == "extract":
        if fmt == "pdf":
            engine = _engine(fmt, ocr_config=req.get("ocr"))
            extracted = engine.extract_document(
                path,
                page_start=req.get("page_start"),
                page_end=req.get("page_end"),
                compact_regions=True,
            )
            base_limits = list(info.get("limitations", []))
            ocr_summary = extracted.get("ocr_summary") or {}
            # Replace the generic total-image count line ONLY when superseded by accurate
            # per-page digital_pages_with_images and OCR limitations from PDFEngine.
            if ocr_summary.get("scanned_or_visual_pages") or ocr_summary.get("digital_pages_with_images"):
                base_limits = [
                    lim for lim in base_limits
                    if "cuyo contenido no se analiza" not in lim
                ]
            for lim in extracted.get("limitations", []):
                if lim not in base_limits:
                    base_limits.append(lim)
            return {
                "ok": True,
                "blocks": extracted["blocks"],
                "ocr_summary": ocr_summary,
                "limitations": base_limits,
                "pages": info.get("pages"),
            }
        return {"ok": True, "blocks": _engine(fmt).extract_text_and_blocks(path), **info}
    if op == "anonymize":
        entities = _deserialize_entities(req["entities"])
        engine = _engine(fmt, ocr_config=req.get("ocr"))
        anonymize_kwargs: Dict[str, Any] = {
            "input_path": path,
            "output_path": req["output"],
            "entities": entities,
            "strategy": AnonymizationStrategy(req["strategy"]),
            "pseudonym_map": {},
            "custom_placeholder": req.get("placeholder"),
        }
        if fmt == "pdf" and (req.get("page_start") is not None or req.get("page_end") is not None):
            anonymize_kwargs["page_start"] = req.get("page_start")
            anonymize_kwargs["page_end"] = req.get("page_end")
        passed, warnings = engine.anonymize(**anonymize_kwargs)
        details = getattr(engine, "last_anonymize_details", {}) or {}
        base_limits = list(info.get("limitations", []))
        if details.get("visual_redaction_applied"):
            base_limits = [lim for lim in base_limits if "cuyo contenido no se analiza" not in lim]
        return {
            "ok": True,
            "verification_passed": passed,
            "warnings": base_limits + warnings,
            "visual_redaction_applied": bool(details.get("visual_redaction_applied", False)),
            "visually_redacted_pages": list(details.get("visually_redacted_pages", [])),
            "verification_details": dict(details.get("verification_details", {})),
        }
    raise ValueError("unknown operation")


def main() -> int:
    try:
        req = json.loads(sys.stdin.read())
        resp = handle(req)
    except DocumentRejected as exc:
        resp = {"ok": False, "code": exc.code, "message": exc.message}
    except MemoryError:
        resp = {"ok": False, "code": "resource_limit", "message": "El documento excede los recursos permitidos."}
    except Exception:  # noqa: BLE001 - never leak document-derived details
        resp = {"ok": False, "code": "processing_error", "message": "No se pudo procesar el documento."}
    sys.stdout.write(json.dumps(resp))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
