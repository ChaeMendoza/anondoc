"""
Dataset v2 schema, loader (native v2 + legacy v1 adapter) and strict Ground Truth validator.

Every annotated entity in Benchmark v2 carries:
- doc_id: parent document identifier
- block_index: 0-based index within doc["blocks"]
- page_or_section: section/page label matching blocks[block_index]["page_or_section"]
- category: valid EntityCategory value
- text: exact character-for-character substring of blocks[block_index]["text"]
- start_char, end_char: exact slice indices inside that block
- justification: non-empty explanation of why the span is PII (or why preserved/ambiguous)
"""
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

from anondoc.domain.entities import EntityCategory
from tests.benchmark.run_benchmark import spans_overlap

VALID_CATEGORIES = {c.value for c in EntityCategory}
DATASET_SCHEMA_VERSION = "2.0.0"


class DatasetValidationError(ValueError):
    """Raised when a Benchmark v2 dataset fails structural or offset integrity validation."""


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_legacy_document(raw_doc: Dict[str, Any]) -> Dict[str, Any]:
    """
    Adapts historical single-text JSONL documents (Phase 0/1/2/3) into the Benchmark v2
    multi-block structure in memory without modifying historical files on disk.
    """
    if "blocks" in raw_doc:
        return raw_doc

    doc_id = raw_doc["id"]
    text = raw_doc["text"]
    blocks = [{"block_index": 0, "page_or_section": "1", "text": text}]

    entities = []
    for ent in raw_doc.get("entities", []):
        entities.append({
            "doc_id": ent.get("doc_id", doc_id),
            "block_index": int(ent.get("block_index", 0)),
            "page_or_section": str(ent.get("page_or_section", "1")),
            "category": ent["category"],
            "text": ent["text"],
            "start_char": int(ent["start_char"]),
            "end_char": int(ent["end_char"]),
            "justification": ent.get("justification", "Anotación histórica heredada"),
        })

    preserve = []
    for span in raw_doc.get("preserve", []):
        preserve.append({
            "doc_id": span.get("doc_id", doc_id),
            "block_index": int(span.get("block_index", 0)),
            "page_or_section": str(span.get("page_or_section", "1")),
            "text": span["text"],
            "start_char": int(span["start_char"]),
            "end_char": int(span["end_char"]),
            "justification": span.get("justification", "Expresión protegida histórica"),
        })

    ambiguous = []
    for span in raw_doc.get("ambiguous", []):
        ambiguous.append({
            "doc_id": span.get("doc_id", doc_id),
            "block_index": int(span.get("block_index", 0)),
            "page_or_section": str(span.get("page_or_section", "1")),
            "text": span["text"],
            "start_char": int(span["start_char"]),
            "end_char": int(span["end_char"]),
            "justification": span.get("justification", "Caso ambiguo histórico"),
        })

    return {
        "id": doc_id,
        "dataset_version": raw_doc.get("dataset_version", "1.0.0-legacy"),
        "domain": raw_doc.get("domain", "legacy"),
        "title": raw_doc.get("title", doc_id),
        "case_tags": list(raw_doc.get("case_tags", [raw_doc.get("domain", "legacy")])),
        "blocks": blocks,
        "entities": entities,
        "preserve": preserve,
        "ambiguous": ambiguous,
    }


def _validate_span_entry(
    entry: Dict[str, Any],
    *,
    kind: str,
    doc_id: str,
    blocks: List[Dict[str, Any]],
    require_category: bool,
) -> Tuple[int, int, int]:
    if not isinstance(entry, dict):
        raise DatasetValidationError(f"{doc_id}: entrada '{kind}' no es un objeto JSON.")

    entry_doc_id = entry.get("doc_id")
    if entry_doc_id != doc_id:
        raise DatasetValidationError(
            f"{doc_id}: '{kind}' tiene doc_id='{entry_doc_id}' distinto del documento padre."
        )

    b_idx = entry.get("block_index")
    if not isinstance(b_idx, int) or isinstance(b_idx, bool) or not (0 <= b_idx < len(blocks)):
        raise DatasetValidationError(
            f"{doc_id}: '{kind}' referencia block_index inválido ({b_idx!r})."
        )

    blk = blocks[b_idx]
    blk_text = blk["text"]
    expected_page = str(blk["page_or_section"])
    if str(entry.get("page_or_section", "")) != expected_page:
        raise DatasetValidationError(
            f"{doc_id}: '{kind}' page_or_section='{entry.get('page_or_section')}' "
            f"no coincide con bloque {b_idx} ('{expected_page}')."
        )

    start = entry.get("start_char")
    end = entry.get("end_char")
    text = entry.get("text")
    if (
        not isinstance(start, int)
        or isinstance(start, bool)
        or not isinstance(end, int)
        or isinstance(end, bool)
        or not isinstance(text, str)
        or not text
    ):
        raise DatasetValidationError(f"{doc_id}: '{kind}' tiene offsets o texto inválidos: {entry!r}")

    if start < 0 or end > len(blk_text) or start >= end:
        raise DatasetValidationError(
            f"{doc_id}: '{kind}' fuera de rango [{start}:{end}] para bloque {b_idx} (len={len(blk_text)})."
        )

    actual_slice = blk_text[start:end]
    if actual_slice != text:
        raise DatasetValidationError(
            f"{doc_id}: '{kind}' desajuste exacto en bloque {b_idx} [{start}:{end}]: "
            f"esperado {text!r}, encontrado {actual_slice!r}."
        )

    justification = entry.get("justification")
    if not isinstance(justification, str) or not justification.strip():
        raise DatasetValidationError(f"{doc_id}: '{kind}' carece de justificación no vacía.")

    if require_category:
        cat = entry.get("category")
        if cat not in VALID_CATEGORIES:
            raise DatasetValidationError(f"{doc_id}: categoría inválida en ground truth: {cat!r}.")

    return b_idx, start, end


def validate_documents(docs: List[Dict[str, Any]]) -> None:
    """Validates an entire list of Benchmark v2 documents strictly; raises DatasetValidationError on any issue."""
    if not docs:
        raise DatasetValidationError("El dataset está vacío.")

    seen_doc_ids = set()
    for doc in docs:
        doc_id = doc.get("id")
        if not isinstance(doc_id, str) or not doc_id.strip():
            raise DatasetValidationError("Documento sin identificador 'id' válido.")
        if doc_id in seen_doc_ids:
            raise DatasetValidationError(f"Identificador de documento duplicado: {doc_id!r}.")
        seen_doc_ids.add(doc_id)

        blocks = doc.get("blocks")
        if not isinstance(blocks, list) or not blocks:
            raise DatasetValidationError(f"{doc_id}: 'blocks' debe ser una lista no vacía.")

        for expected_idx, blk in enumerate(blocks):
            if not isinstance(blk, dict):
                raise DatasetValidationError(f"{doc_id}: bloque {expected_idx} no es un objeto.")
            if blk.get("block_index") != expected_idx:
                raise DatasetValidationError(
                    f"{doc_id}: bloque {expected_idx} tiene block_index={blk.get('block_index')!r}."
                )
            if not isinstance(blk.get("text"), str):
                raise DatasetValidationError(f"{doc_id}: bloque {expected_idx} sin 'text' string.")
            if not str(blk.get("page_or_section", "")).strip():
                raise DatasetValidationError(f"{doc_id}: bloque {expected_idx} sin 'page_or_section'.")

        entities_by_block: Dict[int, List[Tuple[int, int, str]]] = {}
        for ent in doc.get("entities", []):
            b_idx, start, end = _validate_span_entry(
                ent, kind="entities", doc_id=doc_id, blocks=blocks, require_category=True
            )
            entities_by_block.setdefault(b_idx, []).append((start, end, ent["text"]))

        # Enforce zero overlaps among GT entities within each block
        for b_idx, spans in entities_by_block.items():
            ordered = sorted(spans, key=lambda s: (s[0], s[1]))
            for a, b in zip(ordered, ordered[1:]):
                if spans_overlap(a[0], a[1], b[0], b[1]):
                    raise DatasetValidationError(
                        f"{doc_id}: solapamiento en ground truth bloque {b_idx}: {a!r} vs {b!r}."
                    )

        # Validate preserve spans and forbid overlap with GT
        for p_span in doc.get("preserve", []):
            b_idx, start, end = _validate_span_entry(
                p_span, kind="preserve", doc_id=doc_id, blocks=blocks, require_category=False
            )
            for gt_s, gt_e, gt_txt in entities_by_block.get(b_idx, []):
                if spans_overlap(start, end, gt_s, gt_e):
                    raise DatasetValidationError(
                        f"{doc_id}: span 'preserve' {p_span['text']!r} solapa con GT {gt_txt!r} en bloque {b_idx}."
                    )

        # Validate ambiguous spans and forbid overlap with GT
        for a_span in doc.get("ambiguous", []):
            b_idx, start, end = _validate_span_entry(
                a_span, kind="ambiguous", doc_id=doc_id, blocks=blocks, require_category=False
            )
            for gt_s, gt_e, gt_txt in entities_by_block.get(b_idx, []):
                if spans_overlap(start, end, gt_s, gt_e):
                    raise DatasetValidationError(
                        f"{doc_id}: span 'ambiguous' {a_span['text']!r} solapa con GT {gt_txt!r} en bloque {b_idx}."
                    )


def load_dataset(path: Path, *, allow_legacy: bool = True) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Loads, optionally adapts legacy format, validates, and returns (documents, metadata)."""
    raw_lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    docs: List[Dict[str, Any]] = []
    is_legacy = False
    for line_no, line in enumerate(raw_lines, start=1):
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise DatasetValidationError(f"{path.name}:{line_no}: JSON inválido ({exc.msg}).") from None
        if "blocks" not in obj:
            if not allow_legacy:
                raise DatasetValidationError(f"{path.name}:{line_no}: falta campo obligatorio 'blocks'.")
            is_legacy = True
            obj = normalize_legacy_document(obj)
        docs.append(obj)

    validate_documents(docs)

    version = docs[0].get("dataset_version", "1.0.0-legacy" if is_legacy else DATASET_SCHEMA_VERSION)
    meta = {
        "path": str(path),
        "filename": path.name,
        "dataset_version": version,
        "schema_format": "legacy_adapted" if is_legacy else "v2",
        "sha256": file_sha256(path),
        "documents_count": len(docs),
        "blocks_count": sum(len(d["blocks"]) for d in docs),
        "ground_truth_count": sum(len(d.get("entities", [])) for d in docs),
        "preserve_count": sum(len(d.get("preserve", [])) for d in docs),
        "ambiguous_count": sum(len(d.get("ambiguous", [])) for d in docs),
    }
    return docs, meta
