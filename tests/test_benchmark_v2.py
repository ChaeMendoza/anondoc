"""
Unit and integration tests for AnonDoc Benchmark v2 (Phase 2B).

Covers:
1. Metric computation & mathematical reconciliation invariants (per-category, per-tag, per-dataset, global).
2. Strict separation of exact vs partial span matching (never mixed) and best-IoU 1-to-1 bijection.
3. Offset & span error diagnostics (out_of_bounds, text_mismatch, boundary_mismatches, multi-block cells).
4. Ground truth validation rejecting malformed/invalid datasets.
5. Duplicate prediction detection & strict 1-to-1 penalty.
6. Cross-category mismatch diagnostics & strict FP+FN accounting.
7. Ambiguous span exclusion from strict FP and preservation violation reporting.
8. Multi-engine comparison & registry extensibility (ready for future Phase 3 engines).
9. Clean execution without GLiNER (explicit `not_evaluated`, zero simulated scores).
10. Reproducible report generation, dataset SHA-256 manifest, and immutability guard.
"""
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from anondoc.domain.entities import DetectionConfidence, EntityCategory, PIIEntity
from anondoc.domain.interfaces import IPIIDetector
from tests.benchmark.v2.build_dataset_v2 import build_v2_documents
from tests.benchmark.v2.engines import EngineRegistry, EngineResolution
from tests.benchmark.v2.evaluator import aggregate_global_metrics, evaluate_dataset_v2
from tests.benchmark.v2.run_benchmark_v2 import (
    DEFAULT_DATASETS,
    compare_reports,
    run_benchmark_v2,
    save_report_immutable,
)
from tests.benchmark.v2.schema import DatasetValidationError, load_dataset, validate_documents


def _write_jsonl(path: Path, docs):
    path.write_text("\n".join(json.dumps(d, ensure_ascii=False) for d in docs) + "\n", encoding="utf-8")
    return path


def _make_doc(
    doc_id="d1",
    blocks=None,
    entities=None,
    preserve=None,
    ambiguous=None,
    tags=None,
):
    blks = blocks or [{"block_index": 0, "page_or_section": "1", "text": "Dr. Carlos Mendoza, cédula 1710034065."}]
    return {
        "id": doc_id,
        "dataset_version": "2.0.0",
        "domain": "test",
        "title": "Test doc",
        "case_tags": tags or ["unit"],
        "blocks": blks,
        "entities": entities or [],
        "preserve": preserve or [],
        "ambiguous": ambiguous or [],
    }


def _stub_detector(entities):
    det = MagicMock(spec=IPIIDetector)
    det.detect_entities.return_value = list(entities)
    return det


# =====================================================================
# 1. Versioned dataset_v2.jsonl integrity
# =====================================================================


def test_versioned_dataset_v2_is_valid_and_matches_builder():
    ds_path = DEFAULT_DATASETS["v2"]
    assert ds_path.exists()
    docs, meta = load_dataset(ds_path, allow_legacy=False)
    assert meta["dataset_version"] == "2.0.0"
    assert meta["schema_format"] == "v2"
    assert len(docs) >= 18
    assert meta["ground_truth_count"] >= 90
    assert meta["preserve_count"] >= 50
    assert meta["ambiguous_count"] >= 4
    assert len(meta["sha256"]) == 64

    # Check builder produces identical validated structure
    rebuilt = build_v2_documents()
    assert [d["id"] for d in docs] == [d["id"] for d in rebuilt]


# =====================================================================
# 2. Ground truth validation (invalid inputs must fail loudly)
# =====================================================================


@pytest.mark.parametrize(
    "bad_doc,match",
    [
        # Text slice mismatch
        (
            _make_doc(
                entities=[{
                    "doc_id": "d1", "block_index": 0, "page_or_section": "1",
                    "category": "PERSON", "text": "Carlos X", "start_char": 4, "end_char": 18,
                    "justification": "mismatch",
                }]
            ),
            "desajuste exacto",
        ),
        # Out-of-bounds offset
        (
            _make_doc(
                entities=[{
                    "doc_id": "d1", "block_index": 0, "page_or_section": "1",
                    "category": "PERSON", "text": "Carlos", "start_char": 4, "end_char": 999,
                    "justification": "oob",
                }]
            ),
            "fuera de rango",
        ),
        # Invalid category
        (
            _make_doc(
                entities=[{
                    "doc_id": "d1", "block_index": 0, "page_or_section": "1",
                    "category": "FAKE_CATEGORY", "text": "Carlos Mendoza", "start_char": 4, "end_char": 18,
                    "justification": "invalid cat",
                }]
            ),
            "categoría inválida",
        ),
        # Missing justification
        (
            _make_doc(
                entities=[{
                    "doc_id": "d1", "block_index": 0, "page_or_section": "1",
                    "category": "PERSON", "text": "Carlos Mendoza", "start_char": 4, "end_char": 18,
                    "justification": "   ",
                }]
            ),
            "justificación",
        ),
        # Invalid block_index
        (
            _make_doc(
                entities=[{
                    "doc_id": "d1", "block_index": 3, "page_or_section": "1",
                    "category": "PERSON", "text": "Carlos Mendoza", "start_char": 4, "end_char": 18,
                    "justification": "bad block",
                }]
            ),
            "block_index inválido",
        ),
        # Overlapping GT entities in same block
        (
            _make_doc(
                entities=[
                    {
                        "doc_id": "d1", "block_index": 0, "page_or_section": "1",
                        "category": "PERSON", "text": "Carlos Mendoza", "start_char": 4, "end_char": 18,
                        "justification": "gt1",
                    },
                    {
                        "doc_id": "d1", "block_index": 0, "page_or_section": "1",
                        "category": "PERSON", "text": "Mendoza", "start_char": 11, "end_char": 18,
                        "justification": "gt2",
                    },
                ]
            ),
            "solapamiento en ground truth",
        ),
        # Preserve overlapping GT
        (
            _make_doc(
                entities=[{
                    "doc_id": "d1", "block_index": 0, "page_or_section": "1",
                    "category": "PERSON", "text": "Carlos Mendoza", "start_char": 4, "end_char": 18,
                    "justification": "gt1",
                }],
                preserve=[{
                    "doc_id": "d1", "block_index": 0, "page_or_section": "1",
                    "text": "Dr. Carlos", "start_char": 0, "end_char": 10,
                    "justification": "collides",
                }],
            ),
            "preserve",
        ),
        # Ambiguous overlapping GT
        (
            _make_doc(
                entities=[{
                    "doc_id": "d1", "block_index": 0, "page_or_section": "1",
                    "category": "ECUADOR_CEDULA", "text": "1710034065", "start_char": 27, "end_char": 37,
                    "justification": "gt1",
                }],
                ambiguous=[{
                    "doc_id": "d1", "block_index": 0, "page_or_section": "1",
                    "text": "1710034065", "start_char": 27, "end_char": 37,
                    "justification": "collides",
                }],
            ),
            "ambiguous",
        ),
    ],
)
def test_invalid_ground_truth_raises_validation_error(bad_doc, match):
    with pytest.raises(DatasetValidationError, match=match):
        validate_documents([bad_doc])


def test_duplicate_document_ids_rejected():
    d = _make_doc(doc_id="dup_1")
    with pytest.raises(DatasetValidationError, match="duplicado"):
        validate_documents([d, d])


# =====================================================================
# 3. Exact vs partial matching separation & boundary diagnostics
# =====================================================================


def test_exact_and_partial_metrics_are_strictly_separated(tmp_path):
    text = "Comparece María de los Ángeles del Castillo y cédula 1710034065."
    p_start = text.index("María")
    p_end = text.index("Castillo") + len("Castillo")
    c_start = text.index("1710034065")
    c_end = c_start + 10

    ds = _write_jsonl(
        tmp_path / "span_policy.jsonl",
        [
            _make_doc(
                doc_id="d_span",
                blocks=[{"block_index": 0, "page_or_section": "1", "text": text}],
                entities=[
                    {
                        "doc_id": "d_span", "block_index": 0, "page_or_section": "1",
                        "category": "PERSON", "text": text[p_start:p_end],
                        "start_char": p_start, "end_char": p_end, "justification": "full compound name",
                    },
                    {
                        "doc_id": "d_span", "block_index": 0, "page_or_section": "1",
                        "category": "ECUADOR_CEDULA", "text": "1710034065",
                        "start_char": c_start, "end_char": c_end, "justification": "exact cedula",
                    },
                ],
                tags=["particles"],
            )
        ],
    )

    # Detector truncates the PERSON span ("María" only) but matches CEDULA exactly
    det = _stub_detector([
        PIIEntity(
            category=EntityCategory.PERSON,
            original_text="María",
            start_char=p_start,
            end_char=p_start + 5,
            confidence=DetectionConfidence.MEDIUM,
            page_or_section="1",
            block_index=0,
        ),
        PIIEntity(
            category=EntityCategory.ECUADOR_CEDULA,
            original_text="1710034065",
            start_char=c_start,
            end_char=c_end,
            confidence=DetectionConfidence.HIGH,
            page_or_section="1",
            block_index=0,
        ),
    ])

    res = evaluate_dataset_v2(det, ds)
    ex = res["metrics"]["exact"]
    pa = res["metrics"]["partial"]

    # Exact: only CEDULA matches -> TP=1, FP=1, FN=1 (P=0.5, R=0.5, F1=0.5)
    assert (ex["total_tp"], ex["total_fp"], ex["total_fn"]) == (1, 1, 1)
    assert ex["f1_score"] == 0.5

    # Partial: both match -> TP=2, FP=0, FN=0 (P=1.0, R=1.0, F1=1.0)
    assert (pa["total_tp"], pa["total_fp"], pa["total_fn"]) == (2, 0, 0)
    assert pa["f1_score"] == 1.0

    # Boundary mismatch diagnostic captures the truncation explicitly
    assert res["offset_errors"]["boundary_mismatch_count"] == 1
    bm = res["offset_errors"]["boundary_mismatches"][0]
    assert bm["error_type"] == "truncated"
    assert bm["category"] == "PERSON"
    assert bm["end_delta"] < 0


# =====================================================================
# 4. Offset errors (out_of_bounds & text_mismatch) and multi-block cells
# =====================================================================


def test_offset_errors_and_multiblock_same_section_scoring(tmp_path):
    ds = _write_jsonl(
        tmp_path / "offsets.jsonl",
        [
            _make_doc(
                doc_id="d_multi",
                blocks=[
                    {"block_index": 0, "page_or_section": "Tabla 1 (Fila 1, Col 1)", "text": "Dr. Carlos Mendoza"},
                    {"block_index": 1, "page_or_section": "Tabla 1 (Fila 1, Col 1)", "text": "1710034065"},
                ],
                entities=[
                    {
                        "doc_id": "d_multi", "block_index": 0, "page_or_section": "Tabla 1 (Fila 1, Col 1)",
                        "category": "PERSON", "text": "Carlos Mendoza", "start_char": 4, "end_char": 18,
                        "justification": "p1",
                    },
                    {
                        "doc_id": "d_multi", "block_index": 1, "page_or_section": "Tabla 1 (Fila 1, Col 1)",
                        "category": "ECUADOR_CEDULA", "text": "1710034065", "start_char": 0, "end_char": 10,
                        "justification": "p2",
                    },
                ],
            )
        ],
    )

    det = _stub_detector([
        # Text mismatch on block 0 (desynchronized original_text)
        PIIEntity(
            category=EntityCategory.PERSON,
            original_text="Carlos",
            start_char=4,
            end_char=18,
            page_or_section="Tabla 1 (Fila 1, Col 1)",
            block_index=0,
        ),
        # Exact valid prediction on block 1
        PIIEntity(
            category=EntityCategory.ECUADOR_CEDULA,
            original_text="1710034065",
            start_char=0,
            end_char=10,
            page_or_section="Tabla 1 (Fila 1, Col 1)",
            block_index=1,
        ),
        # Out of bounds prediction
        PIIEntity(
            category=EntityCategory.PHONE,
            original_text="0999999999",
            start_char=50,
            end_char=60,
            page_or_section="Tabla 1 (Fila 1, Col 1)",
            block_index=1,
        ),
    ])

    res = evaluate_dataset_v2(det, ds)
    assert res["offset_errors"]["text_mismatch_count"] == 1
    assert res["offset_errors"]["out_of_bounds_count"] == 1
    assert res["metrics"]["exact"]["total_tp"] == 2
    assert res["metrics"]["exact"]["total_fp"] == 1


# =====================================================================
# 5. Duplicates & cross-category mismatches
# =====================================================================


def test_duplicate_predictions_and_category_mismatch(tmp_path):
    text = "Correo: ana@ejemplo.ec y cédula 1710034065."
    e_s = text.index("ana@ejemplo.ec")
    e_e = e_s + len("ana@ejemplo.ec")
    c_s = text.index("1710034065")
    c_e = c_s + 10

    ds = _write_jsonl(
        tmp_path / "dup_cat.jsonl",
        [
            _make_doc(
                doc_id="d_dup",
                blocks=[{"block_index": 0, "page_or_section": "1", "text": text}],
                entities=[
                    {
                        "doc_id": "d_dup", "block_index": 0, "page_or_section": "1",
                        "category": "EMAIL", "text": "ana@ejemplo.ec", "start_char": e_s, "end_char": e_e,
                        "justification": "email",
                    },
                    {
                        "doc_id": "d_dup", "block_index": 0, "page_or_section": "1",
                        "category": "ECUADOR_CEDULA", "text": "1710034065", "start_char": c_s, "end_char": c_e,
                        "justification": "cedula",
                    },
                ],
            )
        ],
    )

    det = _stub_detector([
        # Duplicate EMAIL predictions (2 for 1 GT -> 1 TP, 1 FP, 1 duplicate diagnostic)
        PIIEntity(category=EntityCategory.EMAIL, original_text="ana@ejemplo.ec", start_char=e_s, end_char=e_e, block_index=0),
        PIIEntity(category=EntityCategory.EMAIL, original_text="ana@ejemplo.ec", start_char=e_s, end_char=e_e, block_index=0),
        # Wrong category on cédula (PHONE instead of ECUADOR_CEDULA -> 1 FP PHONE + 1 FN ECUADOR_CEDULA)
        PIIEntity(category=EntityCategory.PHONE, original_text="1710034065", start_char=c_s, end_char=c_e, block_index=0),
    ])

    res = evaluate_dataset_v2(det, ds)
    assert res["duplicate_predictions"]["count"] == 1
    assert res["category_mismatches"]["count"] == 1
    assert res["category_mismatches"]["items"][0]["predicted_category"] == "PHONE"
    assert res["category_mismatches"]["items"][0]["gt_category"] == "ECUADOR_CEDULA"
    assert (res["metrics"]["exact"]["total_tp"], res["metrics"]["exact"]["total_fp"], res["metrics"]["exact"]["total_fn"]) == (1, 2, 1)
    assert res["by_category"]["ECUADOR_CEDULA"]["exact"]["fn"] == 1
    assert res["by_category"]["PHONE"]["exact"]["fp"] == 1


# =====================================================================
# 6. Ambiguous span exclusion & preservation violations
# =====================================================================


def test_ambiguous_exclusion_and_preservation_violations(tmp_path):
    text = "Hospital Básico y correo notificaciones@iess.gob.ec para Juan Pérez."
    h_s, h_e = text.index("Hospital Básico"), text.index("Hospital Básico") + len("Hospital Básico")
    a_s, a_e = text.index("notificaciones@iess.gob.ec"), text.index("notificaciones@iess.gob.ec") + len("notificaciones@iess.gob.ec")
    p_s, p_e = text.index("Juan Pérez"), text.index("Juan Pérez") + len("Juan Pérez")

    ds = _write_jsonl(
        tmp_path / "amb_pres.jsonl",
        [
            _make_doc(
                doc_id="d_amb",
                blocks=[{"block_index": 0, "page_or_section": "1", "text": text}],
                entities=[{
                    "doc_id": "d_amb", "block_index": 0, "page_or_section": "1",
                    "category": "PERSON", "text": "Juan Pérez", "start_char": p_s, "end_char": p_e,
                    "justification": "person",
                }],
                preserve=[{
                    "doc_id": "d_amb", "block_index": 0, "page_or_section": "1",
                    "text": "Hospital Básico", "start_char": h_s, "end_char": h_e,
                    "justification": "institution",
                }],
                ambiguous=[{
                    "doc_id": "d_amb", "block_index": 0, "page_or_section": "1",
                    "text": "notificaciones@iess.gob.ec", "start_char": a_s, "end_char": a_e,
                    "justification": "institutional mailbox",
                }],
            )
        ],
    )

    det = _stub_detector([
        PIIEntity(category=EntityCategory.PERSON, original_text="Juan Pérez", start_char=p_s, end_char=p_e, block_index=0),
        PIIEntity(category=EntityCategory.EMAIL, original_text="notificaciones@iess.gob.ec", start_char=a_s, end_char=a_e, block_index=0),
        PIIEntity(category=EntityCategory.PERSON, original_text="Hospital Básico", start_char=h_s, end_char=h_e, block_index=0),
    ])

    res = evaluate_dataset_v2(det, ds)
    # Ambiguous email is excluded from strict FP and reported in ambiguous_hits
    assert res["ambiguous_hits"]["count"] == 1
    assert res["metrics"]["exact"]["ambiguous_excluded_predictions"] == 1
    assert res["metrics"]["exact"]["total_predictions"] == 3
    assert res["metrics"]["exact"]["effective_predictions"] == 2
    assert res["metrics"]["exact"]["total_tp"] == 1
    assert res["metrics"]["exact"]["total_fp"] == 1  # only Hospital Básico counts as strict FP

    # Preservation violation captures Hospital Básico
    assert res["preservation_violations"]["count"] == 1
    assert res["preservation_violations"]["rate"] == 1.0


def test_ambiguous_cannot_hide_preservation_violation_oversized_fp_or_duplicates(tmp_path):
    """Ambiguous exclusion must never hide real FPs that touch preserve spans, are oversized, or duplicate."""
    text = "Hospital Básico y correo notificaciones@iess.gob.ec en el expediente."
    h_s, h_e = text.index("Hospital Básico"), text.index("Hospital Básico") + len("Hospital Básico")
    a_s, a_e = text.index("notificaciones@iess.gob.ec"), text.index("notificaciones@iess.gob.ec") + len("notificaciones@iess.gob.ec")

    ds = _write_jsonl(
        tmp_path / "amb_guard.jsonl",
        [
            _make_doc(
                doc_id="d_amb_guard",
                blocks=[{"block_index": 0, "page_or_section": "1", "text": text}],
                entities=[],
                preserve=[{
                    "doc_id": "d_amb_guard", "block_index": 0, "page_or_section": "1",
                    "text": "Hospital Básico", "start_char": h_s, "end_char": h_e,
                    "justification": "institution",
                }],
                ambiguous=[{
                    "doc_id": "d_amb_guard", "block_index": 0, "page_or_section": "1",
                    "text": "notificaciones@iess.gob.ec", "start_char": a_s, "end_char": a_e,
                    "justification": "institutional mailbox",
                }],
            )
        ],
    )

    det = _stub_detector([
        # 1. Greedy prediction spanning BOTH preserve and ambiguous -> MUST be strict FP + preservation violation
        PIIEntity(category=EntityCategory.PERSON, original_text=text[h_s:a_e], start_char=h_s, end_char=a_e, block_index=0),
        # 2. First exact prediction on ambiguous -> excluded as ambiguous (1-to-1)
        PIIEntity(category=EntityCategory.EMAIL, original_text="notificaciones@iess.gob.ec", start_char=a_s, end_char=a_e, block_index=0),
        # 3. Duplicate prediction on the same ambiguous span -> MUST NOT be excluded (counts as strict FP + duplicate)
        PIIEntity(category=EntityCategory.EMAIL, original_text="notificaciones@iess.gob.ec", start_char=a_s, end_char=a_e, block_index=0),
    ])

    res = evaluate_dataset_v2(det, ds)
    assert res["ambiguous_hits"]["count"] == 1
    assert res["metrics"]["exact"]["ambiguous_excluded_predictions"] == 1
    assert res["metrics"]["exact"]["total_fp"] == 2  # greedy preserve overlap + duplicate
    assert res["preservation_violations"]["count"] == 1
    assert res["duplicate_predictions"]["count"] == 1


# =====================================================================
# 7. Multi-engine comparison, extensibility & execution without GLiNER
# =====================================================================


def test_engine_comparison_without_gliner_and_extensible_registry(tmp_path):
    text = "Comparece María Elena Salazar, cédula 1710034065."
    ds = _write_jsonl(
        tmp_path / "mini.jsonl",
        [
            _make_doc(
                doc_id="d_cmp",
                blocks=[{"block_index": 0, "page_or_section": "1", "text": text}],
                entities=[
                    {
                        "doc_id": "d_cmp", "block_index": 0, "page_or_section": "1",
                        "category": "PERSON", "text": "María Elena Salazar",
                        "start_char": text.index("María"), "end_char": text.index("Salazar") + 7,
                        "justification": "person",
                    },
                    {
                        "doc_id": "d_cmp", "block_index": 0, "page_or_section": "1",
                        "category": "ECUADOR_CEDULA", "text": "1710034065",
                        "start_char": text.index("1710034065"), "end_char": text.index("1710034065") + 10,
                        "justification": "cedula",
                    },
                ],
            )
        ],
    )

    registry = EngineRegistry()
    # Register a custom 4th engine (simulates future Phase 3 Ollama registration without redesign)
    perfect_det = _stub_detector([
        PIIEntity(
            category=EntityCategory.PERSON,
            original_text="María Elena Salazar",
            start_char=text.index("María"),
            end_char=text.index("Salazar") + 7,
            block_index=0,
        ),
        PIIEntity(
            category=EntityCategory.ECUADOR_CEDULA,
            original_text="1710034065",
            start_char=text.index("1710034065"),
            end_char=text.index("1710034065") + 10,
            block_index=0,
        ),
    ])
    registry.register(
        "custom_future_engine",
        lambda _opts: EngineResolution(
            name="custom_future_engine",
            status="ready",
            available=True,
            detector=perfect_det,
            config={"mode": "custom"},
        ),
    )
    # Force gliner unavailable to test honest not_evaluated reporting regardless of environment
    registry.register(
        "gliner",
        lambda _opts: EngineResolution(
            name="gliner",
            status="not_evaluated",
            available=False,
            detector=None,
            reason="GLiNER no disponible en el entorno local.",
        ),
    )

    report = run_benchmark_v2(
        engine_names=["deterministic", "gliner", "custom_future_engine"],
        dataset_paths={"mini": ds},
        label="test_run",
        registry=registry,
    )

    assert report["schema_version"] == "2.0"
    assert report["run_id"]
    assert report["timestamp_utc"]
    assert report["git"]["commit"]
    assert report["config"]["datasets_manifest"]["mini"]["sha256"]

    assert report["engines"]["deterministic"]["status"] == "evaluated"
    assert report["engines"]["gliner"]["status"] == "not_evaluated"
    assert report["engines"]["gliner"]["available"] is False
    assert report["engines"]["gliner"]["global_summary"] is None
    assert report["engines"]["custom_future_engine"]["status"] == "evaluated"
    assert report["engines"]["custom_future_engine"]["global_summary"]["exact"]["f1_score"] == 1.0

    # Compare two evaluated engines
    cmp_eval = compare_reports(report, report, engine_a="deterministic", engine_b="custom_future_engine")
    assert cmp_eval["comparable"] is True
    assert "exact" in cmp_eval["global_deltas"]
    assert "partial" in cmp_eval["global_deltas"]

    # Comparing against a not_evaluated engine explicitly reports comparable=False
    cmp_missing = compare_reports(report, report, engine_a="deterministic", engine_b="gliner")
    assert cmp_missing["comparable"] is False

    # Reproducible immutable report persistence (refuses overwrite)
    out_file = tmp_path / "run_report.json"
    save_report_immutable(report, out_file)
    assert json.loads(out_file.read_text(encoding="utf-8"))["run_id"] == report["run_id"]
    with pytest.raises(FileExistsError):
        save_report_immutable(report, out_file)


def test_global_aggregation_across_multiple_datasets(tmp_path):
    ds1 = _write_jsonl(
        tmp_path / "a.jsonl",
        [
            _make_doc(
                doc_id="a1",
                blocks=[{"block_index": 0, "page_or_section": "1", "text": "Cédula 1710034065."}],
                entities=[{
                    "doc_id": "a1", "block_index": 0, "page_or_section": "1",
                    "category": "ECUADOR_CEDULA", "text": "1710034065", "start_char": 7, "end_char": 17,
                    "justification": "c1",
                }],
            )
        ],
    )
    ds2 = _write_jsonl(
        tmp_path / "b.jsonl",
        [
            _make_doc(
                doc_id="b1",
                blocks=[{"block_index": 0, "page_or_section": "1", "text": "Correo ana@test.ec."}],
                entities=[{
                    "doc_id": "b1", "block_index": 0, "page_or_section": "1",
                    "category": "EMAIL", "text": "ana@test.ec", "start_char": 7, "end_char": 18,
                    "justification": "e1",
                }],
            )
        ],
    )

    from anondoc.infrastructure.detection.pii_detector import HybridPIIDetector

    det = HybridPIIDetector()
    r1 = evaluate_dataset_v2(det, ds1)
    r2 = evaluate_dataset_v2(det, ds2)
    glob = aggregate_global_metrics({"a": r1, "b": r2})
    assert glob["datasets_count"] == 2
    assert glob["documents_count"] == 2
    assert glob["exact"]["total_ground_truth"] == 2
    assert glob["exact"]["total_tp"] == 2
    assert glob["exact"]["f1_score"] == 1.0
    assert glob["partial"]["f1_score"] == 1.0
