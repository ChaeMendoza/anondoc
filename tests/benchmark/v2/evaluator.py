"""
AnonDoc Benchmark v2 Evaluation Engine.

Strictly separates two span-matching policies (never mixed in one score):
1. `exact`   — same block_index, same category, identical (start_char, end_char), 1-to-1 bijection.
2. `partial` — same block_index, same category, overlapping spans, optimal best-IoU 1-to-1 bijection.

Additional first-class diagnostics:
- Ambiguous span exclusion from strict FP counts (reported separately under `ambiguous_hits`).
- Protected-expression violations (`preservation_violations`).
- Offset & span diagnostics (`out_of_bounds`, `text_mismatch`, `boundary_mismatches`).
- Duplicate predictions and cross-category mismatch diagnostics.
- Per-category, per-tag, per-dataset and global aggregations with mathematical integrity verification.
"""
import math
import os
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import psutil

from anondoc.domain.entities import PIIEntity
from anondoc.domain.interfaces import IPIIDetector
from tests.benchmark.run_benchmark import spans_overlap
from tests.benchmark.v2.schema import load_dataset


def _compute_prf(tp: int, fp: int, fn: int) -> Tuple[float, float, float]:
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2.0 * precision * recall) / (precision + recall) if (precision + recall) > 0 else 0.0
    return round(precision, 4), round(recall, 4), round(f1, 4)


def _span_iou(s1: int, e1: int, s2: int, e2: int) -> float:
    inter = max(0, min(e1, e2) - max(s1, s2))
    if inter <= 0:
        return 0.0
    union = max(e1, e2) - min(s1, s2)
    return inter / float(union) if union > 0 else 0.0


def _classify_boundary_error(pred_s: int, pred_e: int, gt_s: int, gt_e: int) -> str:
    if pred_s <= gt_s and pred_e >= gt_e:
        return "over_extended"
    if pred_s >= gt_s and pred_e <= gt_e:
        return "truncated"
    return "shifted"


def _percentile(sorted_values: List[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return round(sorted_values[0], 3)
    idx = (pct / 100.0) * (len(sorted_values) - 1)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return round(sorted_values[lo], 3)
    frac = idx - lo
    return round(sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo]), 3)


def _resolve_pred_block_index(
    pred: PIIEntity,
    blocks: List[Dict[str, Any]],
    page_to_indices: Dict[str, List[int]],
) -> Optional[int]:
    if pred.block_index is not None and 0 <= pred.block_index < len(blocks):
        return pred.block_index
    matching = page_to_indices.get(str(pred.page_or_section), ())
    if len(matching) == 1:
        return matching[0]
    if len(matching) > 1:
        # Disambiguate by exact text slice when a custom detector omitted block_index
        for idx in matching:
            txt = blocks[idx]["text"]
            if 0 <= pred.start_char < pred.end_char <= len(txt) and txt[pred.start_char:pred.end_char] == pred.original_text:
                return idx
        return matching[0]
    return None


def _build_policy_summary(
    *,
    total_gt: int,
    total_preds: int,
    ambiguous_excluded: int,
    cat_counts: Dict[str, Dict[str, int]],
    total_words: int,
) -> Tuple[Dict[str, Any], Dict[str, Dict[str, Any]]]:
    tp = sum(m["tp"] for m in cat_counts.values())
    fp = sum(m["fp"] for m in cat_counts.values())
    fn = sum(m["fn"] for m in cat_counts.values())
    effective_preds = total_preds - ambiguous_excluded
    p, r, f1 = _compute_prf(tp, fp, fn)

    by_category: Dict[str, Dict[str, Any]] = {}
    for cat in sorted(cat_counts.keys()):
        m = cat_counts[cat]
        cp, cr, cf1 = _compute_prf(m["tp"], m["fp"], m["fn"])
        by_category[cat] = {
            "gt_count": m["gt_count"],
            "pred_count": m["pred_count"],
            "tp": m["tp"],
            "fp": m["fp"],
            "fn": m["fn"],
            "precision": cp,
            "recall": cr,
            "f1": cf1,
        }

    summary = {
        "total_ground_truth": total_gt,
        "total_predictions": total_preds,
        "ambiguous_excluded_predictions": ambiguous_excluded,
        "effective_predictions": effective_preds,
        "total_tp": tp,
        "total_fp": fp,
        "total_fn": fn,
        "precision": p,
        "recall": r,
        "f1_score": f1,
        "fp_per_1000_words": round((fp / total_words) * 1000.0, 2) if total_words > 0 else 0.0,
    }
    return summary, by_category


def evaluate_dataset_v2(
    detector: IPIIDetector,
    dataset_path: Path,
    *,
    allow_legacy: bool = True,
) -> Dict[str, Any]:
    """
    Evaluates any IPIIDetector against a Benchmark v2 (or adapted legacy) JSONL dataset.
    Computes BOTH `exact` and `partial` metrics strictly separately in a single detector pass.
    """
    docs, dataset_meta = load_dataset(dataset_path, allow_legacy=allow_legacy)

    process = psutil.Process(os.getpid())
    mem_before = process.memory_info().rss / (1024 * 1024)

    exact_cats: Dict[str, Dict[str, int]] = defaultdict(lambda: {"gt_count": 0, "pred_count": 0, "tp": 0, "fp": 0, "fn": 0})
    partial_cats: Dict[str, Dict[str, int]] = defaultdict(lambda: {"gt_count": 0, "pred_count": 0, "tp": 0, "fp": 0, "fn": 0})
    tag_exact: Dict[str, Dict[str, int]] = defaultdict(lambda: {"gt_count": 0, "tp": 0, "fp": 0, "fn": 0})
    tag_partial: Dict[str, Dict[str, int]] = defaultdict(lambda: {"gt_count": 0, "tp": 0, "fp": 0, "fn": 0})

    exact_fps: List[Dict[str, Any]] = []
    exact_fns: List[Dict[str, Any]] = []
    partial_fps: List[Dict[str, Any]] = []
    partial_fns: List[Dict[str, Any]] = []

    preservation_violations: List[Dict[str, Any]] = []
    ambiguous_hits: List[Dict[str, Any]] = []
    out_of_bounds_errors: List[Dict[str, Any]] = []
    text_mismatch_errors: List[Dict[str, Any]] = []
    boundary_mismatches: List[Dict[str, Any]] = []
    duplicate_predictions: List[Dict[str, Any]] = []
    category_mismatches: List[Dict[str, Any]] = []

    doc_latencies_ms: List[float] = []
    total_words = 0
    total_predictions = 0
    total_ambiguous_excluded = 0
    total_gt = 0
    total_preserve_spans = 0
    has_disambiguation_telemetry = False
    disamb_totals: Dict[str, int] = defaultdict(int)

    t_total_start = time.perf_counter()

    for doc in docs:
        doc_id = doc["id"]
        blocks = doc["blocks"]
        gt_entities = doc.get("entities", [])
        preserve_spans = doc.get("preserve", [])
        ambiguous_spans = doc.get("ambiguous", [])
        tags = doc.get("case_tags") or [doc.get("domain", "default")]

        total_words += sum(len(b["text"].split()) for b in blocks)
        total_gt += len(gt_entities)
        total_preserve_spans += len(preserve_spans)

        for gt in gt_entities:
            exact_cats[gt["category"]]["gt_count"] += 1
            partial_cats[gt["category"]]["gt_count"] += 1

        page_to_indices: Dict[str, List[int]] = {}
        detector_input = []
        for idx, blk in enumerate(blocks):
            page_to_indices.setdefault(str(blk["page_or_section"]), []).append(idx)
            detector_input.append({"text": blk["text"], "page_or_section": str(blk["page_or_section"])})

        t_doc = time.perf_counter()
        predictions: List[PIIEntity] = list(detector.detect_entities(detector_input))
        doc_latencies_ms.append((time.perf_counter() - t_doc) * 1000.0)
        total_predictions += len(predictions)

        exec_status = getattr(detector, "last_execution_status", None)
        if exec_status is not None:
            d_stats = getattr(exec_status, "disambiguation_stats", None)
            if isinstance(d_stats, dict) and d_stats:
                has_disambiguation_telemetry = True
                for k, v in d_stats.items():
                    if isinstance(v, (int, float)):
                        disamb_totals[k] += int(v)
                if getattr(exec_status, "is_partial", False):
                    disamb_totals["degraded_docs"] += 1

        # Resolve block_index, validate offsets/text, detect duplicates & ambiguous exclusions
        resolved_blocks: List[Optional[int]] = []
        pred_is_ambiguous: List[bool] = []
        seen_pred_keys = set()
        claimed_ambiguous_indices = set()

        for p_idx, pred in enumerate(predictions):
            b_idx = _resolve_pred_block_index(pred, blocks, page_to_indices)
            resolved_blocks.append(b_idx)

            # Duplicate check
            dup_key = (b_idx, pred.category.value, pred.start_char, pred.end_char)
            if dup_key in seen_pred_keys:
                duplicate_predictions.append({
                    "doc_id": doc_id,
                    "block_index": b_idx,
                    "category": pred.category.value,
                    "text": pred.original_text,
                    "span": [pred.start_char, pred.end_char],
                })
            else:
                seen_pred_keys.add(dup_key)

            # Offset & text groundedness checks
            if b_idx is None:
                out_of_bounds_errors.append({
                    "doc_id": doc_id,
                    "block_index": pred.block_index,
                    "page_or_section": pred.page_or_section,
                    "category": pred.category.value,
                    "text": pred.original_text,
                    "span": [pred.start_char, pred.end_char],
                    "reason": "unresolved_block",
                })
            else:
                blk_text = blocks[b_idx]["text"]
                if (
                    pred.start_char < 0
                    or pred.end_char > len(blk_text)
                    or pred.start_char >= pred.end_char
                ):
                    out_of_bounds_errors.append({
                        "doc_id": doc_id,
                        "block_index": b_idx,
                        "page_or_section": str(blocks[b_idx]["page_or_section"]),
                        "category": pred.category.value,
                        "text": pred.original_text,
                        "span": [pred.start_char, pred.end_char],
                        "block_len": len(blk_text),
                        "reason": "span_out_of_bounds",
                    })
                elif blk_text[pred.start_char:pred.end_char] != pred.original_text:
                    text_mismatch_errors.append({
                        "doc_id": doc_id,
                        "block_index": b_idx,
                        "category": pred.category.value,
                        "predicted_text": pred.original_text,
                        "actual_slice": blk_text[pred.start_char:pred.end_char],
                        "span": [pred.start_char, pred.end_char],
                    })

            # Preservation violations
            overlaps_any_preserve = False
            for p_span in preserve_spans:
                if b_idx == p_span["block_index"] and spans_overlap(
                    pred.start_char, pred.end_char, p_span["start_char"], p_span["end_char"]
                ):
                    overlaps_any_preserve = True
                    preservation_violations.append({
                        "doc_id": doc_id,
                        "block_index": b_idx,
                        "preserved": p_span["text"],
                        "category": pred.category.value,
                        "text": pred.original_text,
                        "span": [pred.start_char, pred.end_char],
                        "source_engines": list(pred.source_engines or []),
                    })

            # Strict ambiguous exclusion: a prediction is excluded from FP ONLY if it tightly targets
            # an unclaimed ambiguous span (IoU >= 0.5) and overlaps neither GT nor any preserved expression.
            # This prevents oversized FPs, preservation violations or duplicates from hiding behind ambiguous spans.
            overlaps_any_gt = any(
                b_idx == gt["block_index"]
                and spans_overlap(pred.start_char, pred.end_char, gt["start_char"], gt["end_char"])
                for gt in gt_entities
            )
            matched_amb_idx = None
            matched_amb = None
            if not overlaps_any_gt and not overlaps_any_preserve:
                for a_idx, a in enumerate(ambiguous_spans):
                    if a_idx in claimed_ambiguous_indices:
                        continue
                    if b_idx == a["block_index"] and _span_iou(
                        pred.start_char, pred.end_char, a["start_char"], a["end_char"]
                    ) >= 0.5:
                        matched_amb_idx = a_idx
                        matched_amb = a
                        break
            if matched_amb is not None and matched_amb_idx is not None:
                claimed_ambiguous_indices.add(matched_amb_idx)
                pred_is_ambiguous.append(True)
                total_ambiguous_excluded += 1
                ambiguous_hits.append({
                    "doc_id": doc_id,
                    "block_index": b_idx,
                    "ambiguous_text": matched_amb["text"],
                    "predicted_category": pred.category.value,
                    "predicted_text": pred.original_text,
                    "span": [pred.start_char, pred.end_char],
                })
            else:
                pred_is_ambiguous.append(False)

        # Count effective predictions per category (same effective set for both exact and partial)
        for p_idx, pred in enumerate(predictions):
            if pred_is_ambiguous[p_idx]:
                continue
            exact_cats[pred.category.value]["pred_count"] += 1
            partial_cats[pred.category.value]["pred_count"] += 1

        # ------------------------------------------------------------------
        # POLICY 1: EXACT MATCH (1-to-1 bijection on block, category, start, end)
        # ------------------------------------------------------------------
        exact_matched_gt = set()
        exact_matched_pred = set()
        doc_exact_tp = 0
        doc_exact_fp = 0

        for p_idx, pred in enumerate(predictions):
            if pred_is_ambiguous[p_idx]:
                continue
            b_idx = resolved_blocks[p_idx]
            pred_cat = pred.category.value
            matched_g = None
            for g_idx, gt in enumerate(gt_entities):
                if g_idx in exact_matched_gt:
                    continue
                if (
                    b_idx == gt["block_index"]
                    and pred_cat == gt["category"]
                    and pred.start_char == gt["start_char"]
                    and pred.end_char == gt["end_char"]
                ):
                    matched_g = g_idx
                    break
            if matched_g is not None:
                exact_matched_gt.add(matched_g)
                exact_matched_pred.add(p_idx)
                exact_cats[pred_cat]["tp"] += 1
                doc_exact_tp += 1
            else:
                exact_cats[pred_cat]["fp"] += 1
                doc_exact_fp += 1
                exact_fps.append({
                    "doc_id": doc_id,
                    "block_index": b_idx,
                    "category": pred_cat,
                    "text": pred.original_text,
                    "span": [pred.start_char, pred.end_char],
                    "source_engines": list(pred.source_engines or []),
                })

        doc_exact_fn = 0
        for g_idx, gt in enumerate(gt_entities):
            if g_idx not in exact_matched_gt:
                exact_cats[gt["category"]]["fn"] += 1
                doc_exact_fn += 1
                exact_fns.append({
                    "doc_id": doc_id,
                    "block_index": gt["block_index"],
                    "category": gt["category"],
                    "text": gt["text"],
                    "span": [gt["start_char"], gt["end_char"]],
                    "justification": gt.get("justification", ""),
                })

        # ------------------------------------------------------------------
        # POLICY 2: PARTIAL / OVERLAP MATCH (optimal best-IoU 1-to-1 bijection)
        # ------------------------------------------------------------------
        candidate_pairs: List[Tuple[float, int, int]] = []
        for p_idx, pred in enumerate(predictions):
            if pred_is_ambiguous[p_idx]:
                continue
            b_idx = resolved_blocks[p_idx]
            for g_idx, gt in enumerate(gt_entities):
                if (
                    b_idx == gt["block_index"]
                    and pred.category.value == gt["category"]
                    and spans_overlap(pred.start_char, pred.end_char, gt["start_char"], gt["end_char"])
                ):
                    is_exact_pair = (pred.start_char == gt["start_char"] and pred.end_char == gt["end_char"])
                    iou = _span_iou(pred.start_char, pred.end_char, gt["start_char"], gt["end_char"])
                    score = 2.0 if is_exact_pair else iou
                    candidate_pairs.append((score, p_idx, g_idx))

        # Sort by highest score, tie-break deterministically by prediction then GT index
        candidate_pairs.sort(key=lambda item: (-item[0], item[1], item[2]))

        partial_matched_gt = set()
        partial_matched_pred: Dict[int, int] = {}
        for _score, p_idx, g_idx in candidate_pairs:
            if p_idx in partial_matched_pred or g_idx in partial_matched_gt:
                continue
            partial_matched_pred[p_idx] = g_idx
            partial_matched_gt.add(g_idx)

        doc_partial_tp = 0
        doc_partial_fp = 0
        for p_idx, pred in enumerate(predictions):
            if pred_is_ambiguous[p_idx]:
                continue
            b_idx = resolved_blocks[p_idx]
            pred_cat = pred.category.value
            if p_idx in partial_matched_pred:
                partial_cats[pred_cat]["tp"] += 1
                doc_partial_tp += 1
                g_idx = partial_matched_pred[p_idx]
                gt = gt_entities[g_idx]
                if not (pred.start_char == gt["start_char"] and pred.end_char == gt["end_char"]):
                    boundary_mismatches.append({
                        "doc_id": doc_id,
                        "block_index": b_idx,
                        "category": pred_cat,
                        "error_type": _classify_boundary_error(
                            pred.start_char, pred.end_char, gt["start_char"], gt["end_char"]
                        ),
                        "predicted_text": pred.original_text,
                        "gt_text": gt["text"],
                        "predicted_span": [pred.start_char, pred.end_char],
                        "gt_span": [gt["start_char"], gt["end_char"]],
                        "start_delta": pred.start_char - gt["start_char"],
                        "end_delta": pred.end_char - gt["end_char"],
                        "iou": round(
                            _span_iou(pred.start_char, pred.end_char, gt["start_char"], gt["end_char"]), 4
                        ),
                    })
            else:
                partial_cats[pred_cat]["fp"] += 1
                doc_partial_fp += 1
                partial_fps.append({
                    "doc_id": doc_id,
                    "block_index": b_idx,
                    "category": pred_cat,
                    "text": pred.original_text,
                    "span": [pred.start_char, pred.end_char],
                    "source_engines": list(pred.source_engines or []),
                })
                # Check cross-category mismatch against unmatched GT
                for g_idx, gt in enumerate(gt_entities):
                    if g_idx in partial_matched_gt:
                        continue
                    if (
                        b_idx == gt["block_index"]
                        and pred_cat != gt["category"]
                        and spans_overlap(pred.start_char, pred.end_char, gt["start_char"], gt["end_char"])
                    ):
                        category_mismatches.append({
                            "doc_id": doc_id,
                            "block_index": b_idx,
                            "predicted_category": pred_cat,
                            "gt_category": gt["category"],
                            "predicted_text": pred.original_text,
                            "gt_text": gt["text"],
                            "span": [pred.start_char, pred.end_char],
                        })
                        break

        doc_partial_fn = 0
        for g_idx, gt in enumerate(gt_entities):
            if g_idx not in partial_matched_gt:
                partial_cats[gt["category"]]["fn"] += 1
                doc_partial_fn += 1
                partial_fns.append({
                    "doc_id": doc_id,
                    "block_index": gt["block_index"],
                    "category": gt["category"],
                    "text": gt["text"],
                    "span": [gt["start_char"], gt["end_char"]],
                    "justification": gt.get("justification", ""),
                })

        for tag in tags:
            tag_exact[tag]["gt_count"] += len(gt_entities)
            tag_exact[tag]["tp"] += doc_exact_tp
            tag_exact[tag]["fp"] += doc_exact_fp
            tag_exact[tag]["fn"] += doc_exact_fn

            tag_partial[tag]["gt_count"] += len(gt_entities)
            tag_partial[tag]["tp"] += doc_partial_tp
            tag_partial[tag]["fp"] += doc_partial_fp
            tag_partial[tag]["fn"] += doc_partial_fn

    elapsed_total_ms = (time.perf_counter() - t_total_start) * 1000.0
    mem_after = process.memory_info().rss / (1024 * 1024)
    sorted_lat = sorted(doc_latencies_ms)

    exact_summary, exact_by_cat = _build_policy_summary(
        total_gt=total_gt,
        total_preds=total_predictions,
        ambiguous_excluded=total_ambiguous_excluded,
        cat_counts=exact_cats,
        total_words=total_words,
    )
    partial_summary, partial_by_cat = _build_policy_summary(
        total_gt=total_gt,
        total_preds=total_predictions,
        ambiguous_excluded=total_ambiguous_excluded,
        cat_counts=partial_cats,
        total_words=total_words,
    )

    by_category_combined: Dict[str, Dict[str, Any]] = {}
    for cat in sorted(set(exact_by_cat.keys()) | set(partial_by_cat.keys())):
        by_category_combined[cat] = {
            "exact": exact_by_cat[cat],
            "partial": partial_by_cat[cat],
        }

    by_tag: Dict[str, Dict[str, Any]] = {}
    for tag in sorted(tag_exact.keys()):
        te = tag_exact[tag]
        tp_ = tag_partial[tag]
        ep, er, ef1 = _compute_prf(te["tp"], te["fp"], te["fn"])
        pp, pr, pf1 = _compute_prf(tp_["tp"], tp_["fp"], tp_["fn"])
        by_tag[tag] = {
            "gt_count": te["gt_count"],
            "exact": {"tp": te["tp"], "fp": te["fp"], "fn": te["fn"], "precision": ep, "recall": er, "f1": ef1},
            "partial": {"tp": tp_["tp"], "fp": tp_["fp"], "fn": tp_["fn"], "precision": pp, "recall": pr, "f1": pf1},
        }

    result = {
        "dataset": dataset_meta,
        "matching_policy": {
            "exact": "Mismo block_index, misma categoría y offsets (start_char, end_char) idénticos (biyección 1-a-1).",
            "partial": "Mismo block_index, misma categoría y solapamiento > 0 chars (biyección 1-a-1 óptima por mejor IoU).",
            "ambiguous": "Predicciones que solapan spans marcados en 'ambiguous' sin solapar GT se excluyen de FP estrictos y se reportan aparte.",
        },
        "corpus_stats": {
            "documents_count": len(docs),
            "blocks_count": dataset_meta["blocks_count"],
            "total_words": total_words,
            "total_ground_truth": total_gt,
            "total_preserve_spans": total_preserve_spans,
            "total_ambiguous_spans": dataset_meta["ambiguous_count"],
        },
        "metrics": {
            "exact": exact_summary,
            "partial": partial_summary,
        },
        "by_category": by_category_combined,
        "by_tag": by_tag,
        "preservation_violations": {
            "count": len(preservation_violations),
            "rate": round(len(preservation_violations) / total_preserve_spans, 4) if total_preserve_spans > 0 else 0.0,
            "items": preservation_violations,
        },
        "ambiguous_hits": {
            "count": len(ambiguous_hits),
            "items": ambiguous_hits,
        },
        "offset_errors": {
            "out_of_bounds_count": len(out_of_bounds_errors),
            "text_mismatch_count": len(text_mismatch_errors),
            "boundary_mismatch_count": len(boundary_mismatches),
            "total_span_errors": len(out_of_bounds_errors) + len(text_mismatch_errors) + len(boundary_mismatches),
            "out_of_bounds": out_of_bounds_errors,
            "text_mismatches": text_mismatch_errors,
            "boundary_mismatches": boundary_mismatches,
        },
        "duplicate_predictions": {
            "count": len(duplicate_predictions),
            "items": duplicate_predictions,
        },
        "category_mismatches": {
            "count": len(category_mismatches),
            "items": category_mismatches,
        },
        "errors_detail": {
            "exact": {"false_positives": exact_fps, "false_negatives": exact_fns},
            "partial": {"false_positives": partial_fps, "false_negatives": partial_fns},
        },
        "performance": {
            "elapsed_total_ms": round(elapsed_total_ms, 3),
            "elapsed_avg_per_doc_ms": round(elapsed_total_ms / len(docs), 3) if docs else 0.0,
            "latency_p50_ms": _percentile(sorted_lat, 50.0),
            "latency_p95_ms": _percentile(sorted_lat, 95.0),
            "mem_rss_mb": round(mem_after, 2),
            "mem_delta_mb": round(mem_after - mem_before, 2),
        },
        "disambiguation_summary": dict(disamb_totals) if has_disambiguation_telemetry else None,
    }

    validate_v2_result_integrity(result)
    return result


def validate_v2_result_integrity(result: Dict[str, Any]) -> None:
    """Enforces strict mathematical reconciliation invariants across both exact and partial policies."""
    for policy in ("exact", "partial"):
        s = result["metrics"][policy]
        cats = {k: v[policy] for k, v in result["by_category"].items()}

        sum_gt = sum(c["gt_count"] for c in cats.values())
        sum_pred = sum(c["pred_count"] for c in cats.values())
        sum_tp = sum(c["tp"] for c in cats.values())
        sum_fp = sum(c["fp"] for c in cats.values())
        sum_fn = sum(c["fn"] for c in cats.values())

        assert sum_gt == s["total_ground_truth"], f"{policy}: sum_gt ({sum_gt}) != {s['total_ground_truth']}"
        assert sum_tp == s["total_tp"], f"{policy}: sum_tp ({sum_tp}) != {s['total_tp']}"
        assert sum_fp == s["total_fp"], f"{policy}: sum_fp ({sum_fp}) != {s['total_fp']}"
        assert sum_fn == s["total_fn"], f"{policy}: sum_fn ({sum_fn}) != {s['total_fn']}"
        assert sum_pred == s["effective_predictions"], f"{policy}: sum_pred ({sum_pred}) != {s['effective_predictions']}"
        assert s["total_ground_truth"] == s["total_tp"] + s["total_fn"], f"{policy}: GT != TP + FN"
        assert s["effective_predictions"] == s["total_tp"] + s["total_fp"], f"{policy}: eff_pred != TP + FP"
        assert s["total_predictions"] == s["effective_predictions"] + s["ambiguous_excluded_predictions"]

        detail = result["errors_detail"][policy]
        assert len(detail["false_positives"]) == s["total_fp"], f"{policy}: FP list mismatch"
        assert len(detail["false_negatives"]) == s["total_fn"], f"{policy}: FN list mismatch"

        ep, er, ef1 = _compute_prf(s["total_tp"], s["total_fp"], s["total_fn"])
        assert s["precision"] == ep and s["recall"] == er and s["f1_score"] == ef1

        for cat_name, c in cats.items():
            assert c["gt_count"] == c["tp"] + c["fn"], f"{policy}/{cat_name}: GT != TP + FN"
            assert c["pred_count"] == c["tp"] + c["fp"], f"{policy}/{cat_name}: Pred != TP + FP"

    assert result["metrics"]["partial"]["total_tp"] >= result["metrics"]["exact"]["total_tp"], (
        "Invariant violation: partial TP must be >= exact TP"
    )


def aggregate_global_metrics(dataset_results: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregates per-dataset Benchmark v2 results into mathematically reconciled global metrics."""
    exact_cats: Dict[str, Dict[str, int]] = defaultdict(lambda: {"gt_count": 0, "pred_count": 0, "tp": 0, "fp": 0, "fn": 0})
    partial_cats: Dict[str, Dict[str, int]] = defaultdict(lambda: {"gt_count": 0, "pred_count": 0, "tp": 0, "fp": 0, "fn": 0})

    total_docs = 0
    total_blocks = 0
    total_words = 0
    total_gt = 0
    total_preds = 0
    total_amb_excl = 0
    total_preserve = 0
    total_pres_viol = 0
    total_oob = 0
    total_txt_mm = 0
    total_bnd_mm = 0
    total_dups = 0
    total_cat_mm = 0
    total_elapsed_ms = 0.0
    max_mem_rss_mb = 0.0
    total_mem_delta_mb = 0.0
    disamb_agg: Dict[str, int] = defaultdict(int)
    has_disamb_agg = False

    for res in dataset_results.values():
        cs = res["corpus_stats"]
        total_docs += cs["documents_count"]
        total_blocks += cs["blocks_count"]
        total_words += cs["total_words"]
        total_gt += cs["total_ground_truth"]
        total_preserve += cs["total_preserve_spans"]

        total_preds += res["metrics"]["exact"]["total_predictions"]
        total_amb_excl += res["metrics"]["exact"]["ambiguous_excluded_predictions"]
        total_pres_viol += res["preservation_violations"]["count"]
        total_oob += res["offset_errors"]["out_of_bounds_count"]
        total_txt_mm += res["offset_errors"]["text_mismatch_count"]
        total_bnd_mm += res["offset_errors"]["boundary_mismatch_count"]
        total_dups += res["duplicate_predictions"]["count"]
        total_cat_mm += res["category_mismatches"]["count"]
        total_elapsed_ms += res["performance"]["elapsed_total_ms"]
        max_mem_rss_mb = max(max_mem_rss_mb, float(res["performance"].get("mem_rss_mb", 0.0)))
        total_mem_delta_mb += float(res["performance"].get("mem_delta_mb", 0.0))

        ds_disamb = res.get("disambiguation_summary")
        if isinstance(ds_disamb, dict):
            has_disamb_agg = True
            for k, v in ds_disamb.items():
                if isinstance(v, (int, float)):
                    disamb_agg[k] += int(v)

        for cat, pair in res["by_category"].items():
            for key in ("gt_count", "pred_count", "tp", "fp", "fn"):
                exact_cats[cat][key] += pair["exact"][key]
                partial_cats[cat][key] += pair["partial"][key]

    exact_summary, exact_by_cat = _build_policy_summary(
        total_gt=total_gt,
        total_preds=total_preds,
        ambiguous_excluded=total_amb_excl,
        cat_counts=exact_cats,
        total_words=total_words,
    )
    partial_summary, partial_by_cat = _build_policy_summary(
        total_gt=total_gt,
        total_preds=total_preds,
        ambiguous_excluded=total_amb_excl,
        cat_counts=partial_cats,
        total_words=total_words,
    )

    by_category = {
        cat: {"exact": exact_by_cat[cat], "partial": partial_by_cat[cat]}
        for cat in sorted(set(exact_by_cat.keys()) | set(partial_by_cat.keys()))
    }

    return {
        "datasets_count": len(dataset_results),
        "documents_count": total_docs,
        "blocks_count": total_blocks,
        "total_words": total_words,
        "exact": exact_summary,
        "partial": partial_summary,
        "by_category": by_category,
        "preservation_violations_count": total_pres_viol,
        "preservation_violation_rate": round(total_pres_viol / total_preserve, 4) if total_preserve > 0 else 0.0,
        "offset_errors": {
            "out_of_bounds_count": total_oob,
            "text_mismatch_count": total_txt_mm,
            "boundary_mismatch_count": total_bnd_mm,
            "total_span_errors": total_oob + total_txt_mm + total_bnd_mm,
        },
        "duplicate_predictions_count": total_dups,
        "category_mismatches_count": total_cat_mm,
        "elapsed_total_ms": round(total_elapsed_ms, 3),
        "elapsed_avg_per_doc_ms": round(total_elapsed_ms / total_docs, 3) if total_docs else 0.0,
        "mem_rss_mb": round(max_mem_rss_mb, 2),
        "mem_delta_mb": round(total_mem_delta_mb, 2),
        "disambiguation_summary": dict(disamb_agg) if has_disamb_agg else None,
    }
