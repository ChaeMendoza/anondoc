"""
Explicit, auditable policy governing how contextual disambiguation decisions
may affect candidate PII detections.

Mandatory safety invariants:
1. Original detections are never mutated in span (`start_char`, `end_char`),
   `original_text`, `category`, or `block_index`.
2. New entities can never be introduced by a contextual disambiguator.
3. `UNCERTAIN` verdicts NEVER auto-accept (upgrade) or auto-discard candidates.
4. `HIGH`-confidence entities, mathematically validated hard deterministic categories,
   and dual-confirmed detections cannot be discarded/deselected unless explicitly
   authorized by policy flags (all False by default).
5. Suspected prompt-injection decisions (`reason_code == "prompt_injection_suspected"`)
   are NEVER allowed to suppress or deselect a candidate.
"""
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, List, Optional, Tuple

from anondoc.domain.entities import (
    ContextualDecision,
    DetectionConfidence,
    DisambiguationVerdict,
    EntityCategory,
    PIIEntity,
)

# Categories backed by deterministic algorithms (Modulo 10/11, Luhn, RFC syntax, etc.)
PROTECTED_HARD_CATEGORIES: FrozenSet[EntityCategory] = frozenset({
    EntityCategory.ECUADOR_CEDULA,
    EntityCategory.ECUADOR_RUC,
    EntityCategory.CREDIT_CARD,
    EntityCategory.EMAIL,
    EntityCategory.IP_ADDRESS,
    EntityCategory.PASSPORT,
    EntityCategory.BANK_ACCOUNT,
})

# High-ambiguity categories eligible for local contextual disambiguation by default:
# - PERSON (LOW/MEDIUM): prone to institutional/organization/header false positives
# - VEHICLE_PLATE (LOW/MEDIUM): prone to public/emergency/standard codes (e.g. ECU 911)
# - USERNAME (LOW/MEDIUM): prone to non-personal handles
# Context-gated deterministic categories (ADDRESS, FINANCIAL_DATA, PHONE, MEDICAL_DATA,
# DATE_OF_BIRTH) are retained by default unless explicitly added via custom policy.
DEFAULT_ELIGIBLE_CATEGORIES: FrozenSet[EntityCategory] = frozenset({
    EntityCategory.PERSON,
    EntityCategory.VEHICLE_PLATE,
    EntityCategory.USERNAME,
})

DEFAULT_ELIGIBLE_CONFIDENCES: FrozenSet[DetectionConfidence] = frozenset({
    DetectionConfidence.LOW,
    DetectionConfidence.MEDIUM,
})

VALID_POLICY_ACTIONS: FrozenSet[str] = frozenset({"advisory", "deselect", "filter"})


@dataclass(frozen=True)
class DisambiguationPolicy:
    """
    Controls which candidates are sent for contextual disambiguation and what
    effect authorized `NON_PERSONAL` verdicts may have on the effective output.

    Actions:
    - ``advisory`` : Attach decision metadata only; never deselect or drop.
    - ``deselect`` : Keep candidate in list for human review with ``selected=False``.
    - ``filter``   : Remove authorized ``NON_PERSONAL`` candidates from the effective list
                     (original detections remain archived in detector state).
    """

    action: str = "deselect"
    allow_high_confidence_filter: bool = False
    allow_hard_deterministic_filter: bool = False
    allow_dual_confirmed_filter: bool = False
    min_non_personal_confidence: float = 0.65
    eligible_categories: FrozenSet[EntityCategory] = field(
        default_factory=lambda: DEFAULT_ELIGIBLE_CATEGORIES
    )
    eligible_confidences: FrozenSet[DetectionConfidence] = field(
        default_factory=lambda: DEFAULT_ELIGIBLE_CONFIDENCES
    )

    def __post_init__(self) -> None:
        if self.action not in VALID_POLICY_ACTIONS:
            raise ValueError(
                f"Política de desambiguación inválida: {self.action!r}. "
                f"Permitidas: {sorted(VALID_POLICY_ACTIONS)}"
            )
        if not (0.0 <= self.min_non_personal_confidence <= 1.0):
            raise ValueError("min_non_personal_confidence debe estar en [0.0, 1.0].")

    @classmethod
    def from_name(cls, action: str) -> "DisambiguationPolicy":
        normalized = (action or "deselect").strip().lower()
        if normalized not in VALID_POLICY_ACTIONS:
            normalized = "deselect"
        return cls(action=normalized)

    def is_eligible(self, entity: PIIEntity) -> bool:
        """Returns True iff this candidate is authorized for contextual disambiguation."""
        if entity.is_manual:
            return False
        if entity.category in PROTECTED_HARD_CATEGORIES and not self.allow_hard_deterministic_filter:
            return False
        if entity.category not in self.eligible_categories:
            return False
        if entity.confidence == DetectionConfidence.HIGH and not self.allow_high_confidence_filter:
            return False
        if entity.confidence not in self.eligible_confidences:
            return False
        if len(entity.source_engines or ()) >= 2 and not self.allow_dual_confirmed_filter:
            return False
        return True

    def can_apply_non_personal(self, entity: PIIEntity, decision: ContextualDecision) -> Tuple[bool, str]:
        """
        Verifies defense-in-depth authorization before acting on a `NON_PERSONAL` verdict.
        Returns `(authorized, reason)`.
        """
        if decision.verdict != DisambiguationVerdict.NON_PERSONAL:
            return False, "not_non_personal"
        if decision.reason_code == "prompt_injection_suspected":
            return False, "retained_injection_guard"
        if not self.is_eligible(entity):
            return False, "protected_retained"
        if (
            decision.confidence is not None
            and decision.confidence < self.min_non_personal_confidence
        ):
            return False, "retained_low_confidence"
        return True, "authorized"

    def apply(
        self,
        entities: List[PIIEntity],
        decisions_by_id: Dict[str, ContextualDecision],
    ) -> Tuple[List[PIIEntity], Dict[str, int]]:
        """
        Applies contextual decisions to `entities` under this policy.
        Never mutates spans, offsets, `original_text`, or `category`.
        Returns `(effective_entities, stats)`.
        """
        stats: Dict[str, int] = {
            "total_candidates": len(entities),
            "evaluated": 0,
            "skipped_ineligible": 0,
            "personal_data": 0,
            "non_personal": 0,
            "uncertain": 0,
            "deselected": 0,
            "suppressed": 0,
            "advisory_flagged": 0,
            "protected_retained": 0,
            "injection_guarded": 0,
        }

        effective: List[PIIEntity] = []

        for entity in entities:
            decision: Optional[ContextualDecision] = decisions_by_id.get(entity.id)
            if decision is None:
                if not self.is_eligible(entity):
                    stats["skipped_ineligible"] += 1
                effective.append(entity)
                continue

            stats["evaluated"] += 1
            entity.contextual_decision = decision

            if decision.reason_code == "prompt_injection_suspected":
                stats["injection_guarded"] += 1

            if decision.verdict == DisambiguationVerdict.PERSONAL_DATA:
                stats["personal_data"] += 1
                decision.action_taken = "confirmed_personal"
                self._append_note(
                    entity,
                    f"Desambiguación contextual ({decision.engine}): PERSONAL_DATA [{decision.reason_code}]",
                )
                effective.append(entity)
                continue

            if decision.verdict == DisambiguationVerdict.UNCERTAIN:
                stats["uncertain"] += 1
                if not decision.action_taken or decision.action_taken == "retained":
                    decision.action_taken = "retained_uncertain"
                self._append_note(
                    entity,
                    f"Desambiguación contextual ({decision.engine}): UNCERTAIN [{decision.reason_code}]",
                )
                effective.append(entity)
                continue

            # Verdict is NON_PERSONAL: re-verify authorization before modifying effective suggestions
            stats["non_personal"] += 1
            authorized, auth_reason = self.can_apply_non_personal(entity, decision)
            if not authorized:
                stats["protected_retained"] += 1
                decision.action_taken = auth_reason
                self._append_note(
                    entity,
                    f"Desambiguación contextual ({decision.engine}): NON_PERSONAL retenido por política [{auth_reason}]",
                )
                effective.append(entity)
                continue

            if self.action == "advisory":
                stats["advisory_flagged"] += 1
                decision.action_taken = "advisory_non_personal"
                self._append_note(
                    entity,
                    f"Desambiguación contextual ({decision.engine}): posible no-personal [{decision.reason_code}]",
                )
                effective.append(entity)
            elif self.action == "deselect":
                stats["deselected"] += 1
                decision.action_taken = "deselected_non_personal"
                entity.selected = False
                self._append_note(
                    entity,
                    f"Desambiguación contextual ({decision.engine}): desmarcado como no-personal [{decision.reason_code}]",
                )
                effective.append(entity)
            elif self.action == "filter":
                stats["suppressed"] += 1
                decision.action_taken = "suppressed_non_personal"
                self._append_note(
                    entity,
                    f"Desambiguación contextual ({decision.engine}): suprimido como no-personal [{decision.reason_code}]",
                )
                # Omitted from effective output; original entity & decision remain in detector audit state

        return effective, stats

    @staticmethod
    def _append_note(entity: PIIEntity, note: str) -> None:
        base = (entity.validation_details or "").strip()
        if not base:
            entity.validation_details = note
        elif note not in base:
            entity.validation_details = f"{base} | {note}"
