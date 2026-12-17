/**
 * AnonDoc - Interactive Self-Hosted PDF.js Document Viewer (Stage 4)
 * Uses pinned pdfjs-dist@4.10.38 locally with zero external CDNs, strict CSP compliance
 * (disableFontFace: true, isEvalSupported: false, standardFontDataUrl: '/static/vendor/pdfjs/standard_fonts/'),
 * official coordinate mapping via AnonDocPdfCoords, lazy page rendering, HiDPI support,
 * bidirectional highlight selection, and optional client-side visual search for manual digital entries.
 */
import * as pdfjsLib from "/static/vendor/pdfjs/pdf.min.mjs";

pdfjsLib.GlobalWorkerOptions.workerSrc = "/static/vendor/pdfjs/pdf.worker.min.mjs";

const coords = globalThis.AnonDocPdfCoords;

function prefersReducedMotion() {
  return (
    typeof window !== "undefined" &&
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches
  );
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

class AnonDocPdfViewerController {
  constructor() {
    this.pdfDoc = null;
    this.numPages = 0;
    this.currentPage = 1;
    this.zoomMode = "fit"; // "fit" | numeric string
    this.scale = 1;
    this.extraRotation = 0;
    this.entities = [];
    this.ocrSummary = null;
    this.activeEntityId = null;
    this.onHighlightClick = null;
    this.onLocalFileReattach = null;

    this.pageSlots = new Map(); // pageNum -> { slot, canvas, overlay, rendered, rendering, baseVp, unrotVp, lastViewport }
    this.textContentCache = new Map(); // pageNum -> { items, baseVp, unrotVp }
    this.renderEpoch = 0;
    this.observer = null;
    this.resizeObserver = null;
    this.resizeTimer = null;
    this.scrollTimer = null;

    this.dom = {};
    this._bound = false;
  }

  bindDom() {
    if (this._bound) return;
    this.dom = {
      root: document.getElementById("docViewerPanel"),
      toolbar: document.getElementById("pdfToolbar"),
      stage: document.getElementById("pdfViewerStage"),
      emptyState: document.getElementById("pdfEmptyState"),
      emptyTitle: document.getElementById("pdfEmptyTitle"),
      emptyDesc: document.getElementById("pdfEmptyDesc"),
      reattachWrap: document.getElementById("pdfReattachWrap"),
      reattachInput: document.getElementById("pdfReattachInput"),
      reattachBtn: document.getElementById("pdfReattachBtn"),
      btnPrevPage: document.getElementById("pdfPrevPage"),
      btnNextPage: document.getElementById("pdfNextPage"),
      pageInput: document.getElementById("pdfPageInput"),
      pageTotal: document.getElementById("pdfPageTotal"),
      btnZoomOut: document.getElementById("pdfZoomOut"),
      btnZoomIn: document.getElementById("pdfZoomIn"),
      zoomSelect: document.getElementById("pdfZoomSelect"),
      btnFitWidth: document.getElementById("pdfFitWidth"),
      btnRotate: document.getElementById("pdfRotate"),
      statusBadge: document.getElementById("pdfViewerStatus"),
    };
    if (!this.dom.stage) return;
    this._bound = true;

    const self = this;

    if (this.dom.btnPrevPage) {
      this.dom.btnPrevPage.addEventListener("click", () => self.goToPage(self.currentPage - 1));
    }
    if (this.dom.btnNextPage) {
      this.dom.btnNextPage.addEventListener("click", () => self.goToPage(self.currentPage + 1));
    }
    if (this.dom.pageInput) {
      this.dom.pageInput.addEventListener("change", () => {
        const target = parseInt(self.dom.pageInput.value, 10);
        if (Number.isFinite(target)) {
          self.goToPage(target);
        } else {
          self.dom.pageInput.value = String(self.currentPage);
        }
      });
    }
    if (this.dom.btnZoomOut) {
      this.dom.btnZoomOut.addEventListener("click", () => self.stepZoom(-0.2));
    }
    if (this.dom.btnZoomIn) {
      this.dom.btnZoomIn.addEventListener("click", () => self.stepZoom(0.2));
    }
    if (this.dom.zoomSelect) {
      this.dom.zoomSelect.addEventListener("change", () => {
        const val = self.dom.zoomSelect.value;
        if (val === "fit") {
          self.setZoomMode("fit");
        } else {
          const num = parseFloat(val);
          if (Number.isFinite(num)) self.setScale(num);
        }
      });
    }
    if (this.dom.btnFitWidth) {
      this.dom.btnFitWidth.addEventListener("click", () => self.setZoomMode("fit"));
    }
    if (this.dom.btnRotate) {
      this.dom.btnRotate.addEventListener("click", () => {
        self.extraRotation = (self.extraRotation + 90) % 360;
        self.rerenderAll();
      });
    }
    if (this.dom.reattachBtn && this.dom.reattachInput) {
      this.dom.reattachBtn.addEventListener("click", () => self.dom.reattachInput.click());
      this.dom.reattachInput.addEventListener("change", async (ev) => {
        const file = ev.target.files && ev.target.files[0];
        self.dom.reattachInput.value = "";
        if (!file) return;
        if (file.name && file.name.toLowerCase().endsWith(".pdf")) {
          await self.loadFile(file);
        }
        if (typeof self.onLocalFileReattach === "function") {
          self.onLocalFileReattach(file);
        }
      });
    }

    this.dom.stage.addEventListener("scroll", () => {
      if (!self.pdfDoc) return;
      clearTimeout(self.scrollTimer);
      self.scrollTimer = setTimeout(() => self._syncCurrentPageFromScroll(), 80);
    });

    if (typeof ResizeObserver !== "undefined") {
      this.resizeObserver = new ResizeObserver(() => {
        if (!self.pdfDoc || self.zoomMode !== "fit") return;
        clearTimeout(self.resizeTimer);
        self.resizeTimer = setTimeout(() => self.rerenderAll(), 130);
      });
      this.resizeObserver.observe(this.dom.stage);
    }
  }

  async destroy() {
    this.renderEpoch += 1;
    if (this.observer) {
      this.observer.disconnect();
      this.observer = null;
    }
    this.pageSlots.clear();
    this.textContentCache.clear();
    if (this.pdfDoc) {
      try {
        await this.pdfDoc.destroy();
      } catch (_) {
        // ignore cleanup errors
      }
      this.pdfDoc = null;
    }
    this.numPages = 0;
    this.currentPage = 1;
    this.extraRotation = 0;
    this.activeEntityId = null;
    if (this.dom.stage) {
      this.dom.stage.replaceChildren();
    }
    this._updateToolbarState();
  }

  showFallbackState(title, description, allowLocalReattach) {
    this.bindDom();
    if (this.dom.toolbar) this.dom.toolbar.hidden = true;
    if (this.dom.stage) this.dom.stage.hidden = true;
    if (this.dom.emptyState) {
      this.dom.emptyState.hidden = false;
      if (this.dom.emptyTitle) this.dom.emptyTitle.textContent = title || "Vista previa no disponible";
      if (this.dom.emptyDesc) this.dom.emptyDesc.textContent = description || "";
      if (this.dom.reattachWrap) this.dom.reattachWrap.hidden = !allowLocalReattach;
    }
  }

  async loadFile(file) {
    this.bindDom();
    await this.destroy();
    if (!file) {
      this.showFallbackState(
        "Vista previa local no vinculada",
        "La sesión se recuperó desde el servidor, pero por privacidad el archivo original no se descarga de vuelta. Puedes vincular el mismo PDF desde tu equipo para verlo aquí (permanece solo en tu navegador).",
        true
      );
      return false;
    }

    if (this.dom.emptyState) this.dom.emptyState.hidden = true;
    if (this.dom.toolbar) this.dom.toolbar.hidden = false;
    if (this.dom.stage) {
      this.dom.stage.hidden = false;
      this.dom.stage.replaceChildren(el("div", "pdf-loading-state", "Cargando vista previa local del PDF…"));
    }

    try {
      const bytes = new Uint8Array(await file.arrayBuffer());
      const loadingTask = pdfjsLib.getDocument({
        data: bytes,
        isEvalSupported: false,
        disableFontFace: true,
        standardFontDataUrl: "/static/vendor/pdfjs/standard_fonts/",
      });
      this.pdfDoc = await loadingTask.promise;
      this.numPages = this.pdfDoc.numPages;
      this.currentPage = 1;
      this.zoomMode = "fit";
      this.extraRotation = 0;

      await this._buildPagePlaceholders();
      this._updateToolbarState();
      return true;
    } catch (_) {
      this.showFallbackState(
        "No se pudo renderizar la vista previa del PDF",
        "El documento sigue listo para revisarse y anonimizarse desde el panel de variables.",
        false
      );
      return false;
    }
  }

  setReviewContext(entities, ocrSummary, activeEntityId) {
    this.entities = Array.isArray(entities) ? entities : [];
    this.ocrSummary = ocrSummary || null;
    if (activeEntityId !== undefined) {
      this.activeEntityId = activeEntityId;
    }
    this.refreshHighlights();
  }

  setActiveEntityId(entityId) {
    this.activeEntityId = entityId || null;
    this.pageSlots.forEach((entry) => {
      if (!entry.overlay) return;
      entry.overlay.querySelectorAll(".pdf-highlight").forEach((btn) => {
        const isMatch = btn.dataset.entityId === this.activeEntityId;
        btn.classList.toggle("is-active", isMatch);
      });
    });
  }

  _computeScaleForPage(baseVp) {
    if (this.zoomMode === "fit" && this.dom.stage) {
      const avail = Math.max(280, this.dom.stage.clientWidth - 48);
      return coords.computeFitWidthScale(baseVp, avail, this.extraRotation, 0.45, 2.5);
    }
    return Math.max(0.5, Math.min(2.75, Number(this.scale) || 1));
  }

  async _buildPagePlaceholders() {
    if (!this.pdfDoc || !this.dom.stage) return;
    const epoch = ++this.renderEpoch;
    this.pageSlots.clear();
    if (this.observer) {
      this.observer.disconnect();
      this.observer = null;
    }

    const firstPage = await this.pdfDoc.getPage(1);
    if (epoch !== this.renderEpoch) return;
    const firstBase = firstPage.getViewport({ scale: 1 });
    const defaultScale = this._computeScaleForPage(firstBase);
    this.scale = defaultScale;
    const defaultVp = firstPage.getViewport({
      scale: defaultScale,
      rotation: (firstPage.rotate + this.extraRotation) % 360,
    });

    const frag = document.createDocumentFragment();
    for (let p = 1; p <= this.numPages; p++) {
      const wrapper = el("div", "pdf-page-wrapper");
      wrapper.dataset.page = String(p);

      const pageTag = el("div", "pdf-page-caption", `Página ${p} de ${this.numPages}`);
      const frame = el("div", "pdf-page-frame");
      frame.style.width = `${defaultVp.width}px`;
      frame.style.height = `${defaultVp.height}px`;

      const canvas = document.createElement("canvas");
      canvas.className = "pdf-page-canvas";
      const overlay = el("div", "pdf-highlight-layer");
      overlay.setAttribute("aria-label", `Detecciones en página ${p}`);

      frame.append(canvas, overlay);
      wrapper.append(pageTag, frame);
      frag.appendChild(wrapper);

      this.pageSlots.set(p, {
        pageNum: p,
        wrapper: wrapper,
        frame: frame,
        canvas: canvas,
        overlay: overlay,
        rendered: false,
        rendering: null,
        baseVp: null,
        unrotVp: null,
        lastViewport: null,
      });
    }

    this.dom.stage.replaceChildren(frag);
    this._setupIntersectionObserver(epoch);
    // Render page 1 immediately for instant first paint
    await this.renderPage(1, epoch);
  }

  _setupIntersectionObserver(epoch) {
    if (typeof IntersectionObserver === "undefined" || !this.dom.stage) return;
    const self = this;
    this.observer = new IntersectionObserver(
      (entries) => {
        if (epoch !== self.renderEpoch) return;
        entries.forEach((entry) => {
          if (entry.isIntersecting) {
            const p = parseInt(entry.target.dataset.page, 10);
            if (Number.isFinite(p)) {
              self.renderPage(p, epoch);
            }
          }
        });
      },
      { root: this.dom.stage, rootMargin: "320px 0px" }
    );
    this.pageSlots.forEach((slot) => this.observer.observe(slot.wrapper));
  }

  async renderPage(pageNum, expectedEpoch) {
    const epoch = expectedEpoch !== undefined ? expectedEpoch : this.renderEpoch;
    if (!this.pdfDoc || epoch !== this.renderEpoch) return null;
    const entry = this.pageSlots.get(pageNum);
    if (!entry) return null;
    if (entry.rendered) return entry;
    if (entry.rendering) return entry.rendering;

    entry.rendering = (async () => {
      try {
        const page = await this.pdfDoc.getPage(pageNum);
        if (epoch !== this.renderEpoch) return null;

        const baseVp = page.getViewport({ scale: 1 });
        const unrotVp = page.getViewport({ scale: 1, rotation: 0 });
        const pageScale = this._computeScaleForPage(baseVp);
        if (pageNum === this.currentPage) {
          this.scale = pageScale;
          this._updateZoomLabel();
        }

        const targetRot = (page.rotate + this.extraRotation) % 360;
        const viewport = page.getViewport({ scale: pageScale, rotation: targetRot });
        const dpr = typeof window !== "undefined" ? (window.devicePixelRatio || 1) : 1;
        const metrics = coords.computeCanvasMetrics(viewport, dpr);

        entry.frame.style.width = `${metrics.cssWidth}px`;
        entry.frame.style.height = `${metrics.cssHeight}px`;
        entry.canvas.width = metrics.pixelWidth;
        entry.canvas.height = metrics.pixelHeight;
        entry.canvas.style.width = `${metrics.cssWidth}px`;
        entry.canvas.style.height = `${metrics.cssHeight}px`;

        const ctx = entry.canvas.getContext("2d", { alpha: false });
        await page.render({
          canvasContext: ctx,
          viewport: viewport,
          transform: metrics.transform,
        }).promise;
        if (epoch !== this.renderEpoch) return null;

        entry.baseVp = baseVp;
        entry.unrotVp = unrotVp;
        entry.lastViewport = viewport;
        entry.rendered = true;
        this._renderPageHighlights(entry);
        return entry;
      } catch (_) {
        return null;
      } finally {
        entry.rendering = null;
      }
    })();

    return entry.rendering;
  }

  async rerenderAll() {
    if (!this.pdfDoc) return;
    const preservePage = this.currentPage;
    const epoch = ++this.renderEpoch;
    this.pageSlots.forEach((entry) => {
      entry.rendered = false;
      entry.rendering = null;
    });
    await this.renderPage(preservePage, epoch);
    if (preservePage > 1) this.renderPage(preservePage - 1, epoch);
    if (preservePage < this.numPages) this.renderPage(preservePage + 1, epoch);
    this._updateToolbarState();
  }

  refreshHighlights() {
    this.pageSlots.forEach((entry) => {
      if (entry.rendered && entry.lastViewport) {
        this._renderPageHighlights(entry);
      }
    });
  }

  _categoryColorClass(category) {
    if (category === "PERSON" || category === "USERNAME") return "hl-cat-person";
    if (category === "ECUADOR_CEDULA" || category === "ECUADOR_RUC" || category === "PASSPORT") return "hl-cat-id";
    if (category === "EMAIL" || category === "PHONE" || category === "ADDRESS" || category === "IP_ADDRESS") return "hl-cat-contact";
    if (category === "CREDIT_CARD" || category === "BANK_ACCOUNT" || category === "FINANCIAL_DATA") return "hl-cat-finance";
    if (category === "MEDICAL_DATA") return "hl-cat-medical";
    return "hl-cat-default";
  }

  _collectHighlightsForPage(pageNum) {
    const list = [];
    for (let i = 0; i < this.entities.length; i++) {
      const ent = this.entities[i];
      if (!ent || ent._replacedById) continue;

      // 1. Backend-verified coordinates (pdf_points)
      if (Array.isArray(ent.bounding_boxes) && ent.bounding_boxes.length > 0) {
        for (let j = 0; j < ent.bounding_boxes.length; j++) {
          const b = ent.bounding_boxes[j];
          const bPage = Number(b.page || ent.page_or_section || 1);
          if (bPage === pageNum) {
            list.push({
              entity: ent,
              bbox: b,
              originSpace: coords.resolveBboxOriginSpace(ent, this.ocrSummary, pageNum),
              isClientApprox: false,
              matchIdx: j,
            });
          }
        }
        continue;
      }

      // 2. Client-side approximate visual matches (for digital manual or edited entries)
      if (Array.isArray(ent._clientMatches) && ent._clientMatches.length > 0) {
        for (let k = 0; k < ent._clientMatches.length; k++) {
          const m = ent._clientMatches[k];
          if (Number(m.page) === pageNum) {
            list.push({
              entity: ent,
              bbox: m.bbox,
              originSpace: "unrotated",
              isClientApprox: true,
              matchIdx: k,
            });
          }
        }
        continue;
      }

      // 3. Fallback inherited boxes when an entity was edited and text search hasn't matched
      if (Array.isArray(ent._inheritedBoxes) && ent._inheritedBoxes.length > 0) {
        for (let h = 0; h < ent._inheritedBoxes.length; h++) {
          const ib = ent._inheritedBoxes[h];
          const ibPage = Number(ib.page || ent.page_or_section || 1);
          if (ibPage === pageNum) {
            list.push({
              entity: ent,
              bbox: ib,
              originSpace: "unrotated",
              isClientApprox: true,
              matchIdx: h,
            });
          }
        }
      }
    }
    return list;
  }

  _renderPageHighlights(entry) {
    if (!entry || !entry.overlay || !entry.lastViewport || !entry.baseVp || !entry.unrotVp) return;
    const frag = document.createDocumentFragment();
    const items = this._collectHighlightsForPage(entry.pageNum);
    const self = this;

    items.forEach((item) => {
      const sourceVp = item.originSpace === "displayed" ? entry.baseVp : entry.unrotVp;
      const rect = coords.pdfBboxToViewportRect(item.bbox, sourceVp, entry.lastViewport);
      if (!rect || rect.width < 1 || rect.height < 1) return;

      const btn = document.createElement("button");
      btn.type = "button";
      const cls = [
        "pdf-highlight",
        this._categoryColorClass(item.entity.category),
        item.entity.selected ? "is-selected" : "is-excluded",
      ];
      if (item.entity.id === this.activeEntityId) cls.push("is-active");
      if (item.isClientApprox) cls.push("is-manual-visual");
      btn.className = cls.join(" ");

      btn.dataset.entityId = item.entity.id;
      btn.dataset.matchIdx = String(item.matchIdx);
      btn.style.left = `${rect.left}px`;
      btn.style.top = `${rect.top}px`;
      btn.style.width = `${rect.width}px`;
      btn.style.height = `${rect.height}px`;

      const statusLabel = item.entity.selected ? "Incluida" : "Excluida";
      const sourceNote = item.isClientApprox
        ? " (localización visual aproximada en texto digital)"
        : "";
      btn.title = `${item.entity.original_text} · ${statusLabel}${sourceNote}`;
      btn.setAttribute(
        "aria-label",
        `Ir a variable ${item.entity.original_text}, estado ${statusLabel}${sourceNote}`
      );

      btn.addEventListener("click", () => {
        self.setActiveEntityId(item.entity.id);
        if (typeof self.onHighlightClick === "function") {
          self.onHighlightClick(item.entity.id, {
            page: entry.pageNum,
            matchIdx: item.matchIdx,
            isClientApprox: item.isClientApprox,
          });
        }
      });

      frag.appendChild(btn);
    });

    entry.overlay.replaceChildren(frag);
  }

  /**
   * Navigates to a page and centers the highlight corresponding to `entity`.
   */
  async focusEntity(entity, options) {
    if (!this.pdfDoc || !entity) return { located: false, reason: "no_pdf" };
    const opts = options || {};
    let targetPage = null;
    let targetMatchIdx = typeof opts.matchIdx === "number" ? opts.matchIdx : 0;

    if (Array.isArray(entity.bounding_boxes) && entity.bounding_boxes.length > 0) {
      const box = entity.bounding_boxes[Math.min(targetMatchIdx, entity.bounding_boxes.length - 1)];
      targetPage = Number(box.page || entity.page_or_section || 1);
    } else if (Array.isArray(entity._clientMatches) && entity._clientMatches.length > 0) {
      const m = entity._clientMatches[Math.min(entity._activeClientMatchIdx || 0, entity._clientMatches.length - 1)];
      targetPage = Number(m.page || 1);
      targetMatchIdx = Math.min(entity._activeClientMatchIdx || 0, entity._clientMatches.length - 1);
    } else if (Array.isArray(entity._inheritedBoxes) && entity._inheritedBoxes.length > 0) {
      targetPage = Number(entity._inheritedBoxes[0].page || entity.page_or_section || 1);
    } else {
      const fallbackPage = parseInt(String(entity.page_or_section || ""), 10);
      if (Number.isFinite(fallbackPage) && fallbackPage >= 1 && fallbackPage <= this.numPages) {
        targetPage = fallbackPage;
      }
    }

    if (!targetPage || targetPage < 1 || targetPage > this.numPages) {
      return { located: false, reason: "no_page" };
    }

    this.currentPage = targetPage;
    this.activeEntityId = entity.id;
    this._updateToolbarState();

    const entry = await this.renderPage(targetPage);
    if (!entry) return { located: false, reason: "render_failed" };
    this._renderPageHighlights(entry);

    const behavior = prefersReducedMotion() ? "auto" : "smooth";
    const selector = `.pdf-highlight[data-entity-id="${CSS.escape(entity.id)}"]`;
    const candidates = entry.overlay.querySelectorAll(selector);
    const hl = candidates[targetMatchIdx] || candidates[0] || null;

    if (hl) {
      hl.scrollIntoView({ behavior: behavior, block: "center", inline: "nearest" });
      hl.classList.remove("is-pulsing");
      void hl.offsetWidth;
      hl.classList.add("is-pulsing");
      return { located: true, page: targetPage, hasBox: true };
    }

    entry.wrapper.scrollIntoView({ behavior: behavior, block: "start" });
    return { located: true, page: targetPage, hasBox: false };
  }

  /**
   * Client-side visual-only text locator for manual detections on DIGITAL PDF pages.
   * Explicitly skips scanned/OCR pages and marks every result as approximate visual navigation only
   * (never a backend-certified coordinate).
   */
  async locateManualTextOnDigitalPages(searchText, ocrSummary) {
    if (!this.pdfDoc) return { status: "unavailable", matches: [] };
    const needle = String(searchText || "").trim();
    if (!needle) return { status: "empty", matches: [] };
    const needleLower = needle.toLowerCase();

    const scannedSet = new Set(
      (ocrSummary && Array.isArray(ocrSummary.scanned_or_visual_pages))
        ? ocrSummary.scanned_or_visual_pages.map(Number)
        : []
    );

    const matches = [];
    for (let p = 1; p <= this.numPages; p++) {
      if (scannedSet.has(p)) continue; // Respect OCR coordinate rules on scanned pages

      let cached = this.textContentCache.get(p);
      if (!cached) {
        const page = await this.pdfDoc.getPage(p);
        const unrotVp = page.getViewport({ scale: 1, rotation: 0 });
        const tc = await page.getTextContent();
        cached = { items: tc.items || [], unrotVp: unrotVp };
        this.textContentCache.set(p, cached);
      }

      const unrotVp = cached.unrotVp;
      const items = cached.items;
      for (let i = 0; i < items.length; i++) {
        const it = items[i];
        if (!it || !it.str) continue;
        const hay = it.str.toLowerCase();
        let idx = hay.indexOf(needleLower);
        while (idx !== -1) {
          const tx = pdfjsLib.Util.transform(unrotVp.transform, it.transform);
          const fontH = Math.max(8, Math.hypot(tx[2], tx[3]) || it.height || 11);
          const totalW = Math.max(4, it.width || 0);
          const fracStart = it.str.length > 0 ? idx / it.str.length : 0;
          const fracEnd = it.str.length > 0 ? (idx + needle.length) / it.str.length : 1;

          // Approximate substring span along text baseline in unrotated pdf_points
          const angle = Math.atan2(tx[1], tx[0]);
          const ux = Math.cos(angle);
          const uy = Math.sin(angle);
          const ax = tx[2] / fontH;
          const ay = tx[3] / fontH;
          const xStart = tx[4] + ux * totalW * fracStart;
          const yStart = tx[5] + uy * totalW * fracStart;
          const xEnd = tx[4] + ux * totalW * fracEnd;
          const yEnd = tx[5] + uy * totalW * fracEnd;

          const asc = fontH * 0.92;
          const desc = fontH * 0.22;
          const xs = [
            xStart + ax * asc,
            xEnd + ax * asc,
            xStart - ax * desc,
            xEnd - ax * desc,
          ];
          const ys = [
            yStart + ay * asc,
            yEnd + ay * asc,
            yStart - ay * desc,
            yEnd - ay * desc,
          ];
          const minX = Math.max(0, Math.min.apply(null, xs));
          const maxX = Math.max(minX + 6, Math.max.apply(null, xs));
          const minY = Math.max(0, Math.min.apply(null, ys));
          const maxY = Math.max(minY + 6, Math.max.apply(null, ys));

          matches.push({
            page: p,
            snippet: it.str.trim().slice(0, 80),
            isVisualApproximation: true,
            bbox: {
              x0: Number(minX.toFixed(2)),
              y0: Number(minY.toFixed(2)),
              x1: Number(maxX.toFixed(2)),
              y1: Number(maxY.toFixed(2)),
              coord_space: "pdf_points",
              page: p,
            },
          });
          idx = hay.indexOf(needleLower, idx + Math.max(1, needleLower.length));
        }
      }
    }

    if (matches.length === 0) {
      return { status: "not_found", matches: [] };
    }
    if (matches.length === 1) {
      return { status: "found", matches: matches };
    }
    return { status: "ambiguous", matches: matches };
  }

  async goToPage(pageNum) {
    if (!this.pdfDoc) return;
    const clamped = Math.max(1, Math.min(this.numPages, Number(pageNum) || 1));
    this.currentPage = clamped;
    this._updateToolbarState();
    const entry = await this.renderPage(clamped);
    if (entry && entry.wrapper) {
      entry.wrapper.scrollIntoView({
        behavior: prefersReducedMotion() ? "auto" : "smooth",
        block: "start",
      });
    }
  }

  setZoomMode(mode) {
    this.zoomMode = mode;
    if (this.dom.zoomSelect) {
      this.dom.zoomSelect.value = mode === "fit" ? "fit" : String(this.scale);
    }
    this.rerenderAll();
  }

  setScale(newScale) {
    this.zoomMode = "fixed";
    this.scale = Math.max(0.5, Math.min(2.75, Number(newScale) || 1));
    this._updateZoomLabel();
    this.rerenderAll();
  }

  stepZoom(delta) {
    const next = Math.round((this.scale + delta) * 100) / 100;
    this.setScale(next);
  }

  _syncCurrentPageFromScroll() {
    if (!this.dom.stage || this.pageSlots.size === 0) return;
    const stageRect = this.dom.stage.getBoundingClientRect();
    const midY = stageRect.top + stageRect.height * 0.35;
    let bestPage = this.currentPage;
    let bestDist = Infinity;

    this.pageSlots.forEach((entry) => {
      const r = entry.wrapper.getBoundingClientRect();
      const center = (r.top + r.bottom) / 2;
      const dist = Math.abs(center - midY);
      if (dist < bestDist) {
        bestDist = dist;
        bestPage = entry.pageNum;
      }
    });

    if (bestPage !== this.currentPage) {
      this.currentPage = bestPage;
      this._updateToolbarState();
    }
  }

  _updateZoomLabel() {
    if (!this.dom.zoomSelect) return;
    if (this.zoomMode === "fit") {
      this.dom.zoomSelect.value = "fit";
      return;
    }
    const presets = ["0.75", "1", "1.25", "1.5", "2"];
    const rounded = String(Number(this.scale.toFixed(2)));
    if (presets.includes(rounded)) {
      this.dom.zoomSelect.value = rounded;
    } else {
      let custom = this.dom.zoomSelect.querySelector('option[data-custom="true"]');
      if (!custom) {
        custom = document.createElement("option");
        custom.dataset.custom = "true";
        this.dom.zoomSelect.appendChild(custom);
      }
      custom.value = rounded;
      custom.textContent = `${Math.round(this.scale * 100)}%`;
      this.dom.zoomSelect.value = rounded;
    }
  }

  _updateToolbarState() {
    if (this.dom.pageInput) {
      this.dom.pageInput.value = String(this.currentPage);
      this.dom.pageInput.max = String(Math.max(1, this.numPages));
    }
    if (this.dom.pageTotal) {
      this.dom.pageTotal.textContent = `/ ${this.numPages}`;
    }
    if (this.dom.btnPrevPage) {
      this.dom.btnPrevPage.disabled = !this.pdfDoc || this.currentPage <= 1;
    }
    if (this.dom.btnNextPage) {
      this.dom.btnNextPage.disabled = !this.pdfDoc || this.currentPage >= this.numPages;
    }
    if (this.dom.statusBadge) {
      this.dom.statusBadge.textContent = this.extraRotation
        ? `Rotación +${this.extraRotation}°`
        : "Solo en navegador";
    }
    this._updateZoomLabel();
  }
}

globalThis.AnonDocPdfViewer = new AnonDocPdfViewerController();
if (typeof document !== "undefined" && typeof document.dispatchEvent === "function" && typeof CustomEvent === "function") {
  document.dispatchEvent(new CustomEvent("anondoc:pdfviewer-ready"));
}
