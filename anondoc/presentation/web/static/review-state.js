/**
 * AnonDoc - Review State, Non-Destructive Editing & Visual Grouping Engine
 * Pure client-side logic that preserves individual backend entity IDs,
 * supports non-destructive edit/exclude/restore/revert, computes visual
 * repeated-occurrence groups without fusing backend records, enforces OCR
 * scanned-page editing rules, and builds clean PATCH /detections payloads.
 *
 * Zero external dependencies, zero storage persistence, CSP-safe.
 */
(function (root) {
  "use strict";

  function normalizeText(text) {
    return String(text || "").replace(/\s+/g, " ").trim().toLowerCase();
  }

  function extractPageNumber(entity) {
    if (!entity) return null;
    if (Array.isArray(entity.bounding_boxes) && entity.bounding_boxes.length > 0) {
      const p = Number(entity.bounding_boxes[0].page);
      if (Number.isFinite(p) && p > 0) return p;
    }
    const raw = String(entity.page_or_section || "").trim();
    const direct = Number(raw);
    if (Number.isInteger(direct) && direct > 0) return direct;
    const match = raw.match(/(\d+)/);
    return match ? Number(match[1]) : null;
  }

  /**
   * Initializes transient client-only UI metadata on entities returned from backend
   * without mutating any server-defined fields.
   */
  function hydrateEntities(rawEntities) {
    return (Array.isArray(rawEntities) ? rawEntities : []).map(function (ent) {
      const copy = Object.assign({}, ent);
      copy._origText = ent.original_text;
      copy._origCategory = ent.category;
      copy._origSelected = Boolean(ent.selected);
      copy._isReplacement = false;
      copy._replacesIds = [];
      copy._replacedById = null;
      copy._userAdded = Boolean(ent.is_manual);
      copy._clientMatches = null;
      copy._activeClientMatchIdx = 0;
      return copy;
    });
  }

  /**
   * Returns whether editing `original_text` is permitted for an entity.
   * On scanned/visual PDF pages, visual redaction requires verified OCR bounding boxes,
   * so free-text replacement without coordinates is blocked for safety.
   */
  function canEditEntityText(entity, ocrSummary) {
    if (!entity) return { allowed: false, reason: "Detección no válida." };
    if (entity.content_origin === "ocr") {
      return {
        allowed: false,
        reason: "En páginas escaneadas la anonimización visual requiere coordenadas OCR verificadas; puedes incluir, excluir o cambiar la categoría.",
      };
    }
    if (ocrSummary && Array.isArray(ocrSummary.scanned_or_visual_pages) && ocrSummary.scanned_or_visual_pages.length > 0) {
      const pageNum = extractPageNumber(entity);
      if (pageNum !== null && ocrSummary.scanned_or_visual_pages.includes(pageNum)) {
        return {
          allowed: false,
          reason: "Esta página requiere redacción visual basada en coordenadas OCR; no admite texto manual libre.",
        };
      }
      if (entity.is_manual && !entity._isReplacement && ocrSummary.digital_pages && ocrSummary.digital_pages.length === 0) {
        return {
          allowed: false,
          reason: "Documento completamente escaneado: solo se anonimizan detecciones con coordenadas OCR.",
        };
      }
    }
    return { allowed: true, reason: "" };
  }

  /**
   * Finds all non-replacement entities with identical normalized `original_text`.
   */
  function findSameTextEntities(entities, targetEntity) {
    if (!targetEntity) return [];
    const norm = normalizeText(targetEntity.original_text);
    if (!norm) return [targetEntity];
    return entities.filter(function (e) {
      return !e._replacedById && normalizeText(e.original_text) === norm;
    });
  }

  /**
   * Returns a stable, backend-valid ID (^[A-Za-z0-9_-]+$, <= 64 chars) for manual entities.
   */
  function makeManualId(prefix, existingIds) {
    const used = existingIds instanceof Set ? existingIds : new Set();
    let seq = 1;
    let candidate = "";
    do {
      const rand = Math.random().toString(36).slice(2, 8);
      candidate = (prefix || "manual_") + rand + "_" + seq;
      seq += 1;
    } while (used.has(candidate));
    return candidate.slice(0, 64);
  }

  /**
   * Non-destructively edits an entity (or all identical-text occurrences if scope === "all"):
   * - Changing ONLY category updates the original entity in place (preserving backend ID & bboxes).
   * - Changing original_text on an existing backend entity keeps the original entity in `entities`
   *   with `selected: false` and `_replacedById` pointing to a linked manual replacement entity
   *   so the change is 100% reversible, produces zero duplicates on repeated edits/PATCHes,
   *   and never accidentally anonymizes the old value when all occurrences are edited.
   * - Changing original_text on a pure manual or already-replacement entity updates it in place.
   */
  function applyNonDestructiveEdit(entities, targetId, patch, scope, ocrSummary) {
    const target = entities.find(function (e) { return e.id === targetId; });
    if (!target) return { ok: false, error: "No se encontró la detección seleccionada." };

    const newText = typeof patch.original_text === "string" ? patch.original_text.trim() : target.original_text;
    const newCategory = patch.category || target.category;
    if (!newText) return { ok: false, error: "El texto no puede quedar vacío." };
    if (newText.length > 500) return { ok: false, error: "El texto supera el máximo permitido (500 caracteres)." };

    const textChanged = newText !== target.original_text;
    const targets = scope === "all"
      ? findSameTextEntities(entities, target)
      : [target];

    if (textChanged) {
      for (let i = 0; i < targets.length; i++) {
        const check = canEditEntityText(targets[i], ocrSummary);
        if (!check.allowed) {
          return { ok: false, error: check.reason };
        }
      }
    }

    // Case 1: Only category changed -> update in place, preserving backend IDs and coordinates.
    if (!textChanged) {
      targets.forEach(function (ent) {
        ent.category = newCategory;
      });
      return { ok: true, entities: entities, activeId: target.id, affectedCount: targets.length };
    }

    // Case 2: Target is already a pure manual or replacement entity -> update in place (no duplicate!)
    if (targets.length === 1 && target.is_manual) {
      target.original_text = newText;
      target.category = newCategory;
      target._clientMatches = null;
      target._activeClientMatchIdx = 0;
      return { ok: true, entities: entities, activeId: target.id, affectedCount: 1 };
    }

    // Case 3: Editing original_text of one or more backend entities ->
    // deactivate originals non-destructively and attach a single stable manual replacement entity.
    const existingIds = new Set(entities.map(function (e) { return e.id; }));
    const replacementId = makeManualId("manual_edit_", existingIds);
    const replacedIds = [];
    const inheritedBoxes = [];

    targets.forEach(function (ent) {
      if (ent.is_manual) {
        ent.original_text = newText;
        ent.category = newCategory;
        ent._clientMatches = null;
        return;
      }
      ent.selected = false;
      ent._replacedById = replacementId;
      replacedIds.push(ent.id);
      if (Array.isArray(ent.bounding_boxes)) {
        ent.bounding_boxes.forEach(function (b) { inheritedBoxes.push(b); });
      }
    });

    if (replacedIds.length === 0) {
      return { ok: true, entities: entities, activeId: target.id, affectedCount: targets.length };
    }

    const pages = Array.from(new Set(targets.map(function (t) { return String(t.page_or_section || "1"); })));
    const replacement = {
      id: replacementId,
      category: newCategory,
      original_text: newText,
      confidence: "HIGH",
      context: "Editado desde detección original: «" + target.original_text + "»",
      page_or_section: pages.length === 1 ? pages[0] : pages[0],
      selected: true,
      is_manual: true,
      validation_details: "Editado manualmente por el usuario",
      content_origin: "native_text",
      ocr_confidence: null,
      bounding_boxes: [],
      requires_manual_review: false,
      _origText: target.original_text,
      _origCategory: target._origCategory || target.category,
      _origSelected: true,
      _isReplacement: true,
      _replacesIds: replacedIds,
      _replacedById: null,
      _inheritedBoxes: inheritedBoxes,
      _userAdded: false,
      _clientMatches: null,
      _activeClientMatchIdx: 0,
    };

    const insertIdx = entities.findIndex(function (e) { return e.id === target.id; });
    if (insertIdx >= 0) {
      entities.splice(insertIdx, 0, replacement);
    } else {
      entities.unshift(replacement);
    }

    return { ok: true, entities: entities, activeId: replacementId, affectedCount: replacedIds.length };
  }

  /**
   * Reverts a non-destructive edit back to the original backend entity/entities.
   */
  function revertEdit(entities, entityId) {
    const ent = entities.find(function (e) { return e.id === entityId; });
    if (!ent) return { ok: false, entities: entities };

    // Case A: Reverting a replacement manual entity -> restore all linked original entities
    if (ent._isReplacement && Array.isArray(ent._replacesIds) && ent._replacesIds.length > 0) {
      const restoredIds = ent._replacesIds.slice();
      restoredIds.forEach(function (origId) {
        const orig = entities.find(function (item) { return item.id === origId; });
        if (orig) {
          orig._replacedById = null;
          orig.selected = true;
          if (orig._origCategory) orig.category = orig._origCategory;
        }
      });
      const next = entities.filter(function (item) { return item.id !== entityId; });
      return { ok: true, entities: next, restoredId: restoredIds[0] || null };
    }

    // Case B: Reverting a category-only edit on an original entity
    if (!ent.is_manual && ent._origCategory && ent.category !== ent._origCategory) {
      ent.category = ent._origCategory;
      return { ok: true, entities: entities, restoredId: ent.id };
    }

    return { ok: false, entities: entities };
  }

  /**
   * Non-destructively excludes or restores one entity or all identical-text occurrences.
   */
  function setSelection(entities, targetId, selected, scope) {
    const target = entities.find(function (e) { return e.id === targetId; });
    if (!target) return { ok: false, affectedCount: 0 };
    const list = scope === "all" ? findSameTextEntities(entities, target) : [target];
    list.forEach(function (e) {
      e.selected = Boolean(selected);
    });
    return { ok: true, affectedCount: list.length };
  }

  /**
   * Removes a user-created pure manual entity (not an original backend detection).
   * Original backend entities are excluded instead of deleted to guarantee reversibility.
   */
  function removeOrExcludeEntity(entities, entityId) {
    const ent = entities.find(function (e) { return e.id === entityId; });
    if (!ent) return { entities: entities, action: "none" };
    if (ent._isReplacement) {
      const rev = revertEdit(entities, entityId);
      return { entities: rev.entities, action: "reverted", activeId: rev.restoredId };
    }
    if (ent.is_manual && ent._userAdded) {
      return {
        entities: entities.filter(function (item) { return item.id !== entityId; }),
        action: "removed",
        activeId: null,
      };
    }
    ent.selected = false;
    return { entities: entities, action: "excluded", activeId: ent.id };
  }

  /**
   * Visible entities for the Review UI (hides superseded originals while their
   * replacement manual entity is active; originals remain inside `entities`
   * with `selected: false` so revert & backend sync stay exact).
   */
  function getVisibleEntities(entities) {
    return (Array.isArray(entities) ? entities : []).filter(function (e) {
      return !e._replacedById;
    });
  }

  /**
   * Detects when any normalized text has BOTH selected and excluded occurrences
   * (including when a single occurrence of a repeated value was edited while
   * identical siblings remain selected).
   *
   * Because PDFEngine and DOCXEngine search every selected `original_text` globally
   * across the document, partial selection of identical strings will still redact
   * all identical occurrences.
   */
  function computePartialRepeatWarnings(entities) {
    const byText = new Map();
    (Array.isArray(entities) ? entities : []).forEach(function (e) {
      const norm = normalizeText(e.original_text);
      if (!norm) return;
      let bucket = byText.get(norm);
      if (!bucket) {
        bucket = { text: e.original_text, total: 0, selectedCount: 0, excludedCount: 0, replacedCount: 0 };
        byText.set(norm, bucket);
      }
      bucket.total += 1;
      if (e.selected) {
        bucket.selectedCount += 1;
      } else {
        bucket.excludedCount += 1;
        if (e._replacedById) bucket.replacedCount += 1;
      }
    });

    const warnings = [];
    byText.forEach(function (bucket, normKey) {
      if (bucket.selectedCount > 0 && bucket.excludedCount > 0) {
        warnings.push({
          key: normKey,
          text: bucket.text,
          total: bucket.total,
          selectedCount: bucket.selectedCount,
          excludedCount: bucket.excludedCount,
          replacedCount: bucket.replacedCount,
        });
      }
    });
    return warnings;
  }

  /**
   * Builds visual groups of repeated occurrences WITHOUT fusing backend IDs.
   * Each group retains `items: [entity1, entity2, ...]` with their individual IDs.
   */
  function buildVisualGroups(entities, filters) {
    const f = filters || {};
    const search = normalizeText(f.search || "");
    const catFilter = f.category || "ALL";
    const confFilter = f.confidence || "ALL";
    const statusFilter = f.status || "ALL"; // ALL | SELECTED | EXCLUDED | REVIEW | MANUAL

    const visible = getVisibleEntities(entities).filter(function (e) {
      if (catFilter !== "ALL" && e.category !== catFilter) return false;
      if (confFilter !== "ALL" && e.confidence !== confFilter) return false;
      if (statusFilter === "SELECTED" && !e.selected) return false;
      if (statusFilter === "EXCLUDED" && e.selected) return false;
      if (statusFilter === "REVIEW" && (e.is_manual || (e.confidence === "HIGH" && !e.requires_manual_review))) return false;
      if (statusFilter === "MANUAL" && !e.is_manual) return false;
      if (search) {
        const hay = normalizeText(e.original_text + " " + (e.context || "") + " " + (e.page_or_section || ""));
        if (!hay.includes(search)) return false;
      }
      return true;
    });

    const partialMap = new Map();
    computePartialRepeatWarnings(entities).forEach(function (w) {
      partialMap.set(w.key, w);
    });

    const groupMap = new Map();
    const groups = [];
    visible.forEach(function (ent) {
      const norm = normalizeText(ent.original_text);
      const key = ent.category + "::" + norm;
      let grp = groupMap.get(key);
      if (!grp) {
        grp = {
          key: key,
          normText: norm,
          category: ent.category,
          displayText: ent.original_text,
          items: [],
          selectedCount: 0,
          excludedCount: 0,
          hasManual: false,
          hasReplacement: false,
          needsReview: false,
          pages: [],
          partialRepeatWarning: partialMap.get(norm) || null,
        };
        groupMap.set(key, grp);
        groups.push(grp);
      }
      grp.items.push(ent);
      if (ent.selected) grp.selectedCount += 1;
      else grp.excludedCount += 1;
      if (ent.is_manual) grp.hasManual = true;
      if (ent._isReplacement) grp.hasReplacement = true;
      if (!ent.is_manual && (ent.confidence !== "HIGH" || ent.requires_manual_review)) grp.needsReview = true;
      const pageLabel = String(ent.page_or_section || "").trim();
      if (pageLabel && !grp.pages.includes(pageLabel)) grp.pages.push(pageLabel);
    });

    return groups;
  }

  /**
   * Produces a clean, schema-compliant UpdateDetectionsRequestDTO payload for
   * PATCH /api/v1/documents/{job_id}/detections (zero private fields, zero duplicate IDs).
   */
  function buildPatchPayload(entities) {
    const seen = new Set();
    const out = [];
    (Array.isArray(entities) ? entities : []).forEach(function (e) {
      if (!e || !e.id || seen.has(e.id)) return;
      seen.add(e.id);
      out.push({
        id: String(e.id),
        category: String(e.category),
        original_text: String(e.original_text || ""),
        selected: Boolean(e.selected),
        page_or_section: String(e.page_or_section || "1"),
        is_manual: Boolean(e.is_manual),
      });
    });
    return { entities: out };
  }

  const api = {
    normalizeText: normalizeText,
    extractPageNumber: extractPageNumber,
    hydrateEntities: hydrateEntities,
    canEditEntityText: canEditEntityText,
    findSameTextEntities: findSameTextEntities,
    applyNonDestructiveEdit: applyNonDestructiveEdit,
    revertEdit: revertEdit,
    setSelection: setSelection,
    removeOrExcludeEntity: removeOrExcludeEntity,
    getVisibleEntities: getVisibleEntities,
    computePartialRepeatWarnings: computePartialRepeatWarnings,
    buildVisualGroups: buildVisualGroups,
    buildPatchPayload: buildPatchPayload,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  root.AnonDocReviewState = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
