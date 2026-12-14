"""
Composite PII Detector orchestrating Layer 1 (Deterministic) and Layer 2 (Semantic).
Applies explicit, transparent fusion rules:
1. Exact matches: consolidated with HIGH confidence.
2. Partial matches / span extension: subsumed to union span with HIGH confidence.
3. Category conflicts: hard deterministic validation prevails; soft conflicts keep highest confidence.
4. Unconfirmed detections: NEVER silently dropped. Preserved with their original confidence
   and marked as unconfirmed so human review is not deprived of candidate alerts.
5. Phone false-positive suppression: phone regex matches overlapping verified cards/accounts/cedulas are purged.
"""
import logging
import threading
from typing import Any, Dict, List, Optional, Set, Tuple

from anondoc.domain.entities import (
    ContextualDecision,
    DetectionConfidence,
    DetectionExecutionStatus,
    EntityCategory,
    PIIEntity,
)
from anondoc.domain.interfaces import (
    DetectorBusyError,
    IContextualDisambiguator,
    IPIIDetector,
)
from anondoc.infrastructure.detection.context_analyzer import ContextAnalyzer
from anondoc.infrastructure.detection.disambiguation_policy import DisambiguationPolicy
from anondoc.infrastructure.detection.ollama_disambiguator import build_bounded_context
from anondoc.infrastructure.detection.pii_detector import HybridPIIDetector

ops_log = logging.getLogger("anondoc.ops")
security_log = logging.getLogger("anondoc.security")

# Categories where algorithmic validation (Luhn, Modulo 10/11) or syntax (RFC 5322) is mathematically authoritative
HARD_DETERMINISTIC_CATEGORIES: Set[EntityCategory] = {
    EntityCategory.ECUADOR_CEDULA,
    EntityCategory.ECUADOR_RUC,
    EntityCategory.CREDIT_CARD,
    EntityCategory.EMAIL,
    EntityCategory.IP_ADDRESS,
    EntityCategory.PASSPORT,
    EntityCategory.BANK_ACCOUNT,
}

_CONF_SCORES = {
    DetectionConfidence.HIGH: 3,
    DetectionConfidence.MEDIUM: 2,
    DetectionConfidence.LOW: 1,
}


def _spans_overlap(s1: int, e1: int, s2: int, e2: int) -> bool:
    return max(s1, s2) < min(e1, e2)


def _merge_sources(*entities: PIIEntity) -> List[str]:
    merged: List[str] = []
    for ent in entities:
        for src in ent.source_engines or ():
            if src and src not in merged:
                merged.append(src)
    return merged


class CompositePIIDetector(IPIIDetector):
    """
    Multi-layer hybrid detector combining:
    - Layer 1: Deterministic rules (HybridPIIDetector)
    - Layer 2 (optional): Local semantic detector (e.g. GLiNER)
    - Layer 3 (optional): Local contextual disambiguator (e.g. Ollama) under DisambiguationPolicy
    """

    def __init__(
        self,
        deterministic_detector: Optional[IPIIDetector] = None,
        semantic_detector: Optional[IPIIDetector] = None,
        disambiguator: Optional[IContextualDisambiguator] = None,
        disambiguation_policy: Optional[DisambiguationPolicy] = None,
        context_window_chars: int = 180,
        ollama_config_rejected: bool = False,
    ):
        self.deterministic_detector = deterministic_detector or HybridPIIDetector()
        self.semantic_detector = semantic_detector
        self.disambiguator = disambiguator
        self.disambiguation_policy = disambiguation_policy or DisambiguationPolicy()
        self.context_window_chars = max(40, int(context_window_chars))
        self.ollama_config_rejected = bool(ollama_config_rejected)
        # Per-thread: analyses run concurrently in the API threadpool and must not share state.
        self._state = threading.local()

    @property
    def _semantic_engine_name(self) -> str:
        if self.semantic_detector is None:
            return "semantic"
        explicit = getattr(self.semantic_detector, "name", None)
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip().lower()
        cls_name = type(self.semantic_detector).__name__.lower()
        if "gliner" in cls_name:
            return "gliner"
        return "semantic"

    @property
    def _disambiguator_name(self) -> str:
        if self.disambiguator is None:
            return "disambiguator"
        explicit = getattr(self.disambiguator, "name", None)
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip().lower()
        return type(self.disambiguator).__name__.lower()

    @property
    def is_semantic_available(self) -> bool:
        if self.semantic_detector is None:
            return False
        if hasattr(self.semantic_detector, "is_ready"):
            return bool(self.semantic_detector.is_ready)
        return True

    @property
    def last_execution_status(self) -> DetectionExecutionStatus:
        status = getattr(self._state, "status", None)
        if status is not None:
            return status
        return DetectionExecutionStatus(
            is_partial=False,
            reason=None,
            degraded_engines=[],
            active_engines=["deterministic"],
        )

    @property
    def last_analysis_was_partial(self) -> bool:
        return getattr(self._state, "partial", False)

    @property
    def last_partial_reason(self) -> Optional[str]:
        """'unavailable', 'busy' or 'failed' when the last analysis on this thread was partial."""
        return getattr(self._state, "reason", None)

    @property
    def last_pre_disambiguation_entities(self) -> List[PIIEntity]:
        """Snapshot of original Layer 1/2 detections before optional Layer 3 disambiguation."""
        return list(getattr(self._state, "pre_disambiguation_entities", []) or [])

    @property
    def last_disambiguation_decisions(self) -> List[ContextualDecision]:
        """Auditable list of contextual decisions recorded on the last analysis on this thread."""
        return list(getattr(self._state, "disambiguation_decisions", []) or [])

    def _set_status(
        self,
        *,
        partial: bool,
        reason: Optional[str],
        active_engines: List[str],
        degraded_engines: List[str],
        disambiguation_stats: Optional[Dict[str, int]] = None,
    ) -> None:
        self._state.partial = partial
        self._state.reason = reason
        self._state.status = DetectionExecutionStatus(
            is_partial=partial,
            reason=reason,
            degraded_engines=list(degraded_engines),
            active_engines=list(active_engines),
            disambiguation_stats=dict(disambiguation_stats or {}),
        )

    def _mark(self, partial: bool, reason: Optional[str] = None) -> None:
        sem_name = self._semantic_engine_name
        self._set_status(
            partial=partial,
            reason=reason,
            degraded_engines=[sem_name] if partial else [],
            active_engines=["deterministic"] if partial else ["deterministic", sem_name],
        )

    def detect_entities(self, text_blocks: List[Dict[str, Any]]) -> List[PIIEntity]:
        self._state.pre_disambiguation_entities = []
        self._state.disambiguation_decisions = []
        stage_cb = getattr(self._state, "stage_callback", None)

        if callable(stage_cb):
            stage_cb("detecting_deterministic")
        det_entities = self.deterministic_detector.detect_entities(text_blocks)

        active_engines: List[str] = ["deterministic"]
        degraded_engines: List[str] = []
        partial_reason: Optional[str] = None

        # Layer 2 (semantic detector):
        # Preserve exact Phase 2A semantics when semantic_detector=None and no disambiguator is set.
        expect_semantic = (self.semantic_detector is not None) or (self.disambiguator is None)
        merged_entities: List[PIIEntity] = det_entities

        if expect_semantic:
            sem_name = self._semantic_engine_name
            if not self.is_semantic_available:
                degraded_engines.append(sem_name)
                partial_reason = "unavailable"
            else:
                if callable(stage_cb):
                    stage_cb("detecting_semantic")
                try:
                    sem_entities = self.semantic_detector.detect_entities(text_blocks)
                    active_engines.append(sem_name)
                    if sem_entities:
                        merged_entities = self._fuse_det_and_sem(text_blocks, det_entities, sem_entities)
                except Exception as exc:
                    security_log.warning("event=semantic_inference_failed error=%s", type(exc).__name__)
                    degraded_engines.append(sem_name)
                    partial_reason = "busy" if isinstance(exc, DetectorBusyError) else "failed"

        # Layer 3 (optional contextual disambiguation)
        disamb_stats: Dict[str, int] = {}
        final_entities = merged_entities
        self._state.pre_disambiguation_entities = list(merged_entities)

        if self.disambiguator is not None:
            if callable(stage_cb):
                stage_cb("disambiguating")
            final_entities, disamb_stats, disamb_err_reason = self._apply_disambiguation(
                text_blocks, merged_entities
            )
            disamb_name = self._disambiguator_name
            if disamb_err_reason is not None:
                degraded_engines.append(disamb_name)
                if partial_reason is None:
                    partial_reason = disamb_err_reason
            else:
                active_engines.append(disamb_name)
        elif self.ollama_config_rejected:
            degraded_engines.append("ollama")
            if partial_reason is None:
                partial_reason = "config_rejected"

        self._set_status(
            partial=bool(degraded_engines),
            reason=partial_reason if degraded_engines else None,
            active_engines=active_engines,
            degraded_engines=degraded_engines,
            disambiguation_stats=disamb_stats,
        )
        return final_entities

    def _fuse_det_and_sem(
        self,
        text_blocks: List[Dict[str, Any]],
        det_entities: List[PIIEntity],
        sem_entities: List[PIIEntity],
    ) -> List[PIIEntity]:
        # Index blocks by position so blocks sharing the same page_or_section (e.g. multi-paragraph DOCX cells)
        # never collide during fusion, while preserving compatibility with stubs that omit block_index.
        page_to_indices: Dict[str, List[int]] = {}
        for idx, blk in enumerate(text_blocks):
            page_to_indices.setdefault(str(blk.get("page_or_section", "1")), []).append(idx)

        def _group_key(ent: PIIEntity) -> Tuple[str, Any]:
            if ent.block_index is not None and 0 <= ent.block_index < len(text_blocks):
                return ("idx", ent.block_index)
            matching = page_to_indices.get(str(ent.page_or_section), ())
            if len(matching) == 1:
                return ("idx", matching[0])
            return ("page", str(ent.page_or_section))

        blocks_map: Dict[Tuple[str, Any], List[PIIEntity]] = {}
        for ent in det_entities:
            blocks_map.setdefault(_group_key(ent), []).append(ent)

        sem_map: Dict[Tuple[str, Any], List[PIIEntity]] = {}
        for ent in sem_entities:
            sem_map.setdefault(_group_key(ent), []).append(ent)

        all_merged: List[PIIEntity] = []
        all_keys = list(dict.fromkeys(list(blocks_map.keys()) + list(sem_map.keys())))

        for key in all_keys:
            det_list = blocks_map.get(key, [])
            sem_list = sem_map.get(key, [])
            if key[0] == "idx":
                block_text: Optional[str] = text_blocks[key[1]].get("text", "")
            else:
                matching = page_to_indices.get(key[1], ())
                block_text = text_blocks[matching[0]].get("text", "") if len(matching) == 1 else None
            merged_block = self._merge_page_entities(det_list, sem_list, block_text=block_text)
            if key[0] == "idx":
                for ent in merged_block:
                    if ent.block_index is None:
                        ent.block_index = key[1]
            all_merged.extend(merged_block)

        return all_merged

    def _apply_disambiguation(
        self,
        text_blocks: List[Dict[str, Any]],
        entities: List[PIIEntity],
    ) -> Tuple[List[PIIEntity], Dict[str, int], Optional[str]]:
        """
        Runs optional Layer 3 contextual disambiguation on policy-eligible candidates.
        Guarantees:
        - Original detections are preserved on any disambiguator failure.
        - Entity spans, offsets, original_text, category and block_index are immutable.
        - Only policy-authorized decisions alter the effective output.
        """
        if self.disambiguator is None:
            return entities, {}, None
        disamb_name = self._disambiguator_name

        try:
            available = bool(self.disambiguator.is_available())
        except Exception as exc:
            security_log.warning(
                "event=contextual_availability_check_failed engine=%s error=%s",
                disamb_name,
                type(exc).__name__,
            )
            return entities, {"total_candidates": len(entities), "evaluated": 0, "errors": 1}, "unavailable"

        if not available:
            return entities, {"total_candidates": len(entities), "evaluated": 0}, "unavailable"

        # Map pages -> block indices for bounded context lookup
        page_to_indices: Dict[str, List[int]] = {}
        for idx, blk in enumerate(text_blocks):
            page_to_indices.setdefault(str(blk.get("page_or_section", "1")), []).append(idx)

        eligible_pairs: List[Tuple[PIIEntity, str]] = []
        immutable_snapshots: Dict[str, Tuple[int, int, str, EntityCategory, Optional[int]]] = {}
        eligible_ids: Set[str] = set()

        for ent in entities:
            if not self.disambiguation_policy.is_eligible(ent):
                continue
            blk_text: Optional[str] = None
            if ent.block_index is not None and 0 <= ent.block_index < len(text_blocks):
                blk_text = text_blocks[ent.block_index].get("text", "")
            else:
                matching = page_to_indices.get(str(ent.page_or_section), ())
                if len(matching) == 1:
                    blk_text = text_blocks[matching[0]].get("text", "")

            bounded_ctx = build_bounded_context(
                blk_text,
                ent.start_char,
                ent.end_char,
                fallback_context=ent.context,
                window_chars=self.context_window_chars,
            )
            eligible_pairs.append((ent, bounded_ctx))
            eligible_ids.add(ent.id)
            immutable_snapshots[ent.id] = (
                ent.start_char,
                ent.end_char,
                ent.original_text,
                ent.category,
                ent.block_index,
            )

        if not eligible_pairs:
            return entities, {
                "total_candidates": len(entities),
                "evaluated": 0,
                "skipped_ineligible": len(entities),
            }, None

        try:
            raw_decisions = self.disambiguator.disambiguate_candidates(eligible_pairs)
        except Exception as exc:
            security_log.warning(
                "event=contextual_disambiguation_failed engine=%s error=%s",
                disamb_name,
                type(exc).__name__,
            )
            # Restore immutable fields in case a buggy disambiguator attempted in-place mutation
            self._restore_immutable_fields(entities, immutable_snapshots)
            err_reason = "busy" if isinstance(exc, DetectorBusyError) else "failed"
            return entities, {
                "total_candidates": len(entities),
                "evaluated": 0,
                "errors": 1,
            }, err_reason

        # Enforce immutability of spans, original_text, category, and block_index
        self._restore_immutable_fields(entities, immutable_snapshots)

        # Accept ONLY decisions targeting known eligible entity IDs (forbid invented entities)
        decisions_by_id: Dict[str, ContextualDecision] = {}
        valid_decisions: List[ContextualDecision] = []
        for dec in raw_decisions or ():
            if not isinstance(dec, ContextualDecision):
                continue
            if dec.entity_id not in eligible_ids or dec.entity_id in decisions_by_id:
                security_log.warning("event=disambiguator_invalid_entity_id engine=%s", disamb_name)
                continue
            decisions_by_id[dec.entity_id] = dec
            valid_decisions.append(dec)

        self._state.disambiguation_decisions = valid_decisions
        effective_entities, stats = self.disambiguation_policy.apply(entities, decisions_by_id)

        # Merge operational error/timeout telemetry exposed by the disambiguator
        call_stats = getattr(self.disambiguator, "last_call_stats", None)
        degraded_reason: Optional[str] = None
        if isinstance(call_stats, dict):
            for key in ("attempted", "succeeded", "cache_hits", "errors", "timeouts", "invalid_responses", "skipped_budget", "timed_out_budget"):
                if key in call_stats:
                    stats[key] = int(call_stats[key])
            if "injection_guarded" in call_stats:
                stats["injection_guarded"] = max(
                    stats.get("injection_guarded", 0), int(call_stats["injection_guarded"])
                )
            attempted = int(call_stats.get("attempted", 0))
            errors = int(call_stats.get("errors", 0))
            timed_out_budget = int(call_stats.get("timed_out_budget", 0))
            if attempted > 0 and errors > 0:
                degraded_reason = "failed"
            elif timed_out_budget > 0:
                degraded_reason = "timeout"

        return effective_entities, stats, degraded_reason

    @staticmethod
    def _restore_immutable_fields(
        entities: List[PIIEntity],
        snapshots: Dict[str, Tuple[int, int, str, EntityCategory, Optional[int]]],
    ) -> None:
        for ent in entities:
            snap = snapshots.get(ent.id)
            if snap is None:
                continue
            s_char, e_char, orig_txt, cat, b_idx = snap
            if (
                ent.start_char != s_char
                or ent.end_char != e_char
                or ent.original_text != orig_txt
                or ent.category != cat
                or ent.block_index != b_idx
            ):
                security_log.warning("event=disambiguator_mutation_reverted category=%s", cat.value)
                ent.start_char = s_char
                ent.end_char = e_char
                ent.original_text = orig_txt
                ent.category = cat
                ent.block_index = b_idx

    def _merge_page_entities(
        self,
        det_entities: List[PIIEntity],
        sem_entities: List[PIIEntity],
        block_text: Optional[str] = None,
    ) -> List[PIIEntity]:
        """
        Applies explicit fusion rules:
        - Rule 1: High-confidence hard deterministic entities are authoritative.
        - Rule 2: Suppress greedy PHONE regex matches that overlap with valid cards, cédulas, or accounts.
        - Rule 3: Suppress semantic entities that overlap with valid hard deterministic entities.
        - Rule 4: Match and subsume overlapping entities of the same category (union span, HIGH confidence,
                  with original_text and context recomputed from block_text).
        - Rule 5: Resolve category conflicts (hard deterministic > soft semantic; higher confidence wins).
        - Rule 6: Unconfirmed detections from BOTH layers are RETAINED (no silent data loss).
        """
        # 1. Authoritative hard deterministic entities
        hard_entities = [
            e for e in det_entities
            if e.category in HARD_DETERMINISTIC_CATEGORIES and e.confidence == DetectionConfidence.HIGH
        ]

        # Also consider valid bank accounts as authoritative against phone regex
        account_entities = [
            e for e in det_entities
            if e.category == EntityCategory.BANK_ACCOUNT
        ]
        authoritative_numbers = hard_entities + account_entities

        # 2. Filter out deterministic PHONE false positives that overlap with verified numbers
        sanitized_det: List[PIIEntity] = []
        for det in det_entities:
            if det.category == EntityCategory.PHONE:
                overlaps_auth = any(
                    _spans_overlap(det.start_char, det.end_char, a.start_char, a.end_char)
                    for a in authoritative_numbers
                )
                if overlaps_auth:
                    continue
            sanitized_det.append(det)

        # 3. Discard semantic predictions that collide with hard deterministic entities
        valid_sem: List[PIIEntity] = []
        for sem in sem_entities:
            overlaps_hard = any(
                _spans_overlap(sem.start_char, sem.end_char, h.start_char, h.end_char)
                for h in hard_entities
            )
            if overlaps_hard:
                continue
            valid_sem.append(sem)

        final_entities: List[PIIEntity] = []
        matched_sem_ids = set()

        # 4 & 5. Process deterministic entities and pair with semantic predictions
        for det in sanitized_det:
            # Check for overlapping semantic entities
            overlapping_sems = [
                s for s in valid_sem
                if _spans_overlap(det.start_char, det.end_char, s.start_char, s.end_char)
            ]

            if not overlapping_sems:
                # Rule 6A: Unconfirmed deterministic detection. NEVER drop it.
                # Retain with original confidence and inform the reviewer.
                if det not in hard_entities:
                    det.validation_details = (
                        f"{det.validation_details or 'Detección determinista'} (sin confirmación semántica)"
                    )
                final_entities.append(det)
                continue

            same_cat_sems = [s for s in overlapping_sems if s.category == det.category]
            if same_cat_sems:
                # Rule 4: Same category -> Subsume to union span across all overlapping semantic hits
                # and elevate to HIGH confidence.
                same_cat_sems.sort(
                    key=lambda s: (_CONF_SCORES[s.confidence], s.end_char - s.start_char),
                    reverse=True,
                )
                best_sem = same_cat_sems[0]
                new_start, new_end = det.start_char, det.end_char
                for sem in same_cat_sems:
                    matched_sem_ids.add(sem.id)
                    sem_start, sem_end = sem.start_char, sem.end_char
                    if det.category == EntityCategory.PERSON:
                        # Never absorb an administrative header ("Firmado Digitalmente por") into a person span.
                        inner = ContextAnalyzer.refine_person_span(sem.original_text, 0, len(sem.original_text))
                        if inner is None:
                            sem_start, sem_end = det.start_char, det.end_char
                        else:
                            sem_start = sem.start_char + inner[0]
                            sem_end = sem.start_char + inner[1]
                    new_start = min(new_start, sem_start)
                    new_end = max(new_end, sem_end)

                det.start_char = new_start
                det.end_char = new_end
                if block_text is not None and 0 <= new_start < new_end <= len(block_text):
                    det.original_text = block_text[new_start:new_end]
                    det.context = ContextAnalyzer.extract_window(block_text, new_start, new_end)
                det.confidence = DetectionConfidence.HIGH
                det.source_engines = _merge_sources(det, *same_cat_sems)
                det.validation_details = (
                    f"Confirmación dual y span ampliado: Reglas deterministas + {best_sem.validation_details}"
                )
                final_entities.append(det)
            else:
                # Rule 5: Category conflict on overlapping span
                overlapping_sems.sort(
                    key=lambda s: (_CONF_SCORES[s.confidence], s.end_char - s.start_char),
                    reverse=True,
                )
                best_sem = overlapping_sems[0]
                matched_sem_ids.add(best_sem.id)
                if det.category in HARD_DETERMINISTIC_CATEGORIES and det.confidence == DetectionConfidence.HIGH:
                    # Hard deterministic takes precedence
                    final_entities.append(det)
                else:
                    # Soft category conflict (e.g. PERSON vs ADDRESS)
                    # Compare confidence levels
                    if _CONF_SCORES[best_sem.confidence] > _CONF_SCORES[det.confidence]:
                        final_entities.append(best_sem)
                    else:
                        # Deterministic has equal or higher confidence; retain deterministic
                        det.validation_details = (
                            f"{det.validation_details or 'Detección determinista'} "
                            f"(solapa con {best_sem.category.value} semántico)"
                        )
                        final_entities.append(det)

        # Rule 6B: Unconfirmed semantic entities (detected by semantic layer but missed by regex)
        for sem in valid_sem:
            if sem.id not in matched_sem_ids:
                # Check it doesn't collide with any already accepted entity
                collides = any(
                    _spans_overlap(sem.start_char, sem.end_char, f.start_char, f.end_char)
                    for f in final_entities
                )
                if not collides:
                    final_entities.append(sem)

        # 6. Final deduplication and overlap cleanup
        return HybridPIIDetector._resolve_overlaps(final_entities)
