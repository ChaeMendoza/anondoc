/**
 * AnonDoc - Native Enriched Structured DOCX Document Viewer (Stage 5)
 * Zero external dependencies, DOM-only rendering, strict CSP compliance.
 *
 * Parses OOXML packages exclusively in browser memory using native
 * ZIP Central Directory parsing + DecompressionStream('deflate-raw') + DOMParser.
 * Produces deterministic structural labels matching AnonDoc's backend DOCXEngine:
 *   - Encabezado Sección N / Pie de Página Sección N
 *   - Párrafo N (preserving headings, bold/italic/underline, split runs, lists, page/section breaks)
 *   - Tabla T (Fila R, Col C)
 *   - Cuadro de texto N / Nota al pie N / Nota final N / Comentario N
 *
 * Never invents locations; clearly reports visual limitations (images, SmartArt,
 * charts, advanced Word layout) and unlocated entities.
 */

const W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main";
const R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships";
const MAX_ZIP_ENTRIES = 2000;
const MAX_UNCOMPRESSED_TOTAL = 50 * 1024 * 1024;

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

function readUint16(dv, off) {
  return dv.getUint16(off, true);
}

function readUint32(dv, off) {
  return dv.getUint32(off, true);
}

async function inflateRaw(compressedBytes) {
  if (typeof DecompressionStream !== "function") {
    throw new Error("El navegador no admite descompresión nativa (DecompressionStream).");
  }
  const ds = new DecompressionStream("deflate-raw");
  const writer = ds.writable.getWriter();
  const writePromise = writer.write(compressedBytes).then(() => writer.close());
  const chunks = [];
  const reader = ds.readable.getReader();
  while (true) {
    const step = await reader.read();
    if (step.done) break;
    chunks.push(step.value);
  }
  await writePromise;
  const total = chunks.reduce((sum, c) => sum + c.length, 0);
  const out = new Uint8Array(total);
  let pos = 0;
  for (let i = 0; i < chunks.length; i++) {
    out.set(chunks[i], pos);
    pos += chunks[i].length;
  }
  return out;
}

/**
 * Extracts only XML and .rels parts under `word/` from a DOCX ZIP archive
 * in browser memory with strict anti-zip-bomb entry/size guards.
 */
export async function unzipDocxXmlEntries(bytes) {
  if (!bytes || bytes.length < 22) {
    throw new Error("Archivo DOCX demasiado pequeño o inválido.");
  }
  const dv = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const minPos = Math.max(0, bytes.length - 65557);
  let eocdPos = -1;
  for (let i = bytes.length - 22; i >= minPos; i--) {
    if (readUint32(dv, i) === 0x06054b50) {
      eocdPos = i;
      break;
    }
  }
  if (eocdPos < 0) {
    throw new Error("No se encontró el directorio ZIP del documento DOCX.");
  }

  const entryCount = readUint16(dv, eocdPos + 10);
  const cdOffset = readUint32(dv, eocdPos + 16);
  if (entryCount > MAX_ZIP_ENTRIES) {
    throw new Error("El paquete DOCX excede el límite seguro de entradas.");
  }

  const decoder = new TextDecoder("utf-8");
  const entries = new Map();
  let cursor = cdOffset;
  let totalUncompressed = 0;
  let hasMediaImages = false;
  let hasChartsOrDiagrams = false;

  for (let idx = 0; idx < entryCount; idx++) {
    if (cursor + 46 > bytes.length || readUint32(dv, cursor) !== 0x02014b50) break;
    const method = readUint16(dv, cursor + 10);
    const compSize = readUint32(dv, cursor + 20);
    const uncompSize = readUint32(dv, cursor + 24);
    const nameLen = readUint16(dv, cursor + 28);
    const extraLen = readUint16(dv, cursor + 30);
    const commentLen = readUint16(dv, cursor + 32);
    const localHeaderOff = readUint32(dv, cursor + 42);
    const name = decoder.decode(bytes.subarray(cursor + 46, cursor + 46 + nameLen));
    cursor += 46 + nameLen + extraLen + commentLen;

    if (/^word\/media\//i.test(name)) {
      hasMediaImages = true;
      continue;
    }
    if (/^word\/(charts|diagrams)\//i.test(name)) {
      hasChartsOrDiagrams = true;
      continue;
    }
    if (!/^word\/.+\.(xml|rels)$/i.test(name)) continue;

    totalUncompressed += uncompSize;
    if (totalUncompressed > MAX_UNCOMPRESSED_TOTAL) {
      throw new Error("El contenido XML del DOCX excede el límite seguro en navegador.");
    }
    if (localHeaderOff + 30 > bytes.length) continue;

    const lhNameLen = readUint16(dv, localHeaderOff + 26);
    const lhExtraLen = readUint16(dv, localHeaderOff + 28);
    const dataStart = localHeaderOff + 30 + lhNameLen + lhExtraLen;
    if (dataStart + compSize > bytes.length) continue;
    const slice = bytes.subarray(dataStart, dataStart + compSize);

    let raw;
    if (method === 0) {
      raw = slice;
    } else if (method === 8) {
      raw = await inflateRaw(slice);
    } else {
      continue;
    }
    entries.set(name, decoder.decode(raw));
  }

  return { entries, hasMediaImages, hasChartsOrDiagrams };
}

function parseXmlSafe(xmlText) {
  const parser = new DOMParser();
  const doc = parser.parseFromString(xmlText, "application/xml");
  if (doc.querySelector("parsererror")) return null;
  return doc;
}

function directChildrenByLocal(node, localName) {
  const out = [];
  if (!node || !node.childNodes) return out;
  for (let i = 0; i < node.childNodes.length; i++) {
    const ch = node.childNodes[i];
    if (ch.nodeType === 1 && ch.localName === localName) out.push(ch);
  }
  return out;
}

function firstChildByLocal(node, localName) {
  if (!node || !node.childNodes) return null;
  for (let i = 0; i < node.childNodes.length; i++) {
    const ch = node.childNodes[i];
    if (ch.nodeType === 1 && ch.localName === localName) return ch;
  }
  return null;
}

function extractParagraphModel(pNode) {
  const pPr = firstChildByLocal(pNode, "pPr");
  let styleId = "";
  let isList = false;
  let hasPageBreakBefore = false;
  let sectPr = null;

  if (pPr) {
    const pStyle = firstChildByLocal(pPr, "pStyle");
    if (pStyle) styleId = pStyle.getAttribute("w:val") || pStyle.getAttributeNS(W_NS, "val") || "";
    if (firstChildByLocal(pPr, "numPr")) isList = true;
    if (firstChildByLocal(pPr, "pageBreakBefore")) hasPageBreakBefore = true;
    sectPr = firstChildByLocal(pPr, "sectPr");
  }
  if (/list/i.test(styleId)) isList = true;

  let headingLevel = 0;
  const hMatch = styleId.match(/^(?:Heading|T[ií]tulo)\s*(\d)$/i);
  if (hMatch) headingLevel = Math.min(4, Number(hMatch[1]));

  const runs = [];
  let hasPageBreakInside = false;
  let embeddedGraphics = 0;

  function walkRuns(parent) {
    for (let i = 0; i < parent.childNodes.length; i++) {
      const ch = parent.childNodes[i];
      if (ch.nodeType !== 1) continue;
      const ln = ch.localName;
      if (ln === "hyperlink" || ln === "ins" || ln === "smartTag" || ln === "sdt" || ln === "sdtContent") {
        walkRuns(ch);
        continue;
      }
      if (ln !== "r") continue;

      const rPr = firstChildByLocal(ch, "rPr");
      const bold = Boolean(rPr && firstChildByLocal(rPr, "b"));
      const italic = Boolean(rPr && firstChildByLocal(rPr, "i"));
      const underline = Boolean(rPr && firstChildByLocal(rPr, "u"));

      for (let j = 0; j < ch.childNodes.length; j++) {
        const sub = ch.childNodes[j];
        if (sub.nodeType !== 1) continue;
        const sln = sub.localName;
        if (sln === "t") {
          runs.push({ text: sub.textContent || "", bold, italic, underline });
        } else if (sln === "tab") {
          runs.push({ text: "\t", bold, italic, underline });
        } else if (sln === "br") {
          const btype = sub.getAttribute("w:type") || sub.getAttributeNS(W_NS, "type") || "";
          if (btype === "page") {
            hasPageBreakInside = true;
          } else {
            runs.push({ text: "\n", bold, italic, underline });
          }
        } else if (sln === "footnoteReference") {
          const fid = sub.getAttribute("w:id") || sub.getAttributeNS(W_NS, "id") || "";
          runs.push({ text: "", refType: "footnote", refId: fid });
        } else if (sln === "endnoteReference") {
          const eid = sub.getAttribute("w:id") || sub.getAttributeNS(W_NS, "id") || "";
          runs.push({ text: "", refType: "endnote", refId: eid });
        } else if (sln === "drawing" || sln === "pict" || sln === "object") {
          const hasTxbx = sub.getElementsByTagNameNS(W_NS, "txbxContent").length > 0;
          if (!hasTxbx) embeddedGraphics += 1;
        }
      }
    }
  }
  walkRuns(pNode);

  return {
    fullText: runs.map((r) => r.text).join(""),
    runs,
    styleId,
    headingLevel,
    isList,
    hasPageBreakBefore,
    hasPageBreakInside,
    embeddedGraphics,
    sectPr,
  };
}

function extractHeaderFooterText(xmlStr) {
  const xmlDoc = parseXmlSafe(xmlStr);
  if (!xmlDoc) return "";
  const ps = xmlDoc.getElementsByTagNameNS(W_NS, "p");
  const parts = [];
  for (let i = 0; i < ps.length; i++) {
    const model = extractParagraphModel(ps[i]);
    const t = model.fullText.trim();
    if (t) parts.push(t);
  }
  return parts.join(" ");
}

function getSectHeaderFooterRefs(sectPr) {
  const refs = { header: null, footer: null };
  if (!sectPr) return refs;
  const pick = (list) => {
    let fallback = null;
    for (let i = 0; i < list.length; i++) {
      const node = list[i];
      const t = node.getAttribute("w:type") || node.getAttributeNS(W_NS, "type") || "default";
      const rid = node.getAttribute("r:id") || node.getAttributeNS(R_NS, "id");
      if (t === "default" && rid) return rid;
      if (!fallback && rid) fallback = rid;
    }
    return fallback;
  };
  refs.header = pick(directChildrenByLocal(sectPr, "headerReference"));
  refs.footer = pick(directChildrenByLocal(sectPr, "footerReference"));
  return refs;
}

/**
 * Parses a DOCX byte buffer into a rich structured model whose block labels
 * correspond 1-to-1 with AnonDoc's backend DOCXEngine.
 */
export async function parseDocxStructured(bytes) {
  const t0 = typeof performance !== "undefined" ? performance.now() : Date.now();
  const unpacked = await unzipDocxXmlEntries(bytes);
  const entries = unpacked.entries;
  const docXml = entries.get("word/document.xml");
  if (!docXml) {
    throw new Error("No se encontró el contenido principal (word/document.xml) en el DOCX.");
  }

  const relsMap = new Map();
  const relsXml = entries.get("word/_rels/document.xml.rels");
  if (relsXml) {
    const rDoc = parseXmlSafe(relsXml);
    if (rDoc) {
      const relNodes = rDoc.getElementsByTagName("Relationship");
      for (let i = 0; i < relNodes.length; i++) {
        const id = relNodes[i].getAttribute("Id");
        const target = relNodes[i].getAttribute("Target") || "";
        if (id && target) {
          const norm = target.startsWith("word/") ? target : "word/" + target.replace(/^\.?\//, "");
          relsMap.set(id, norm);
        }
      }
    }
  }

  const docDom = parseXmlSafe(docXml);
  const body = docDom ? firstChildByLocal(docDom.documentElement, "body") : null;
  if (!body) {
    throw new Error("Estructura XML del documento DOCX no válida.");
  }

  const sections = [];
  let currentItems = [];
  let paragraphCounter = 0;
  let tableCounter = 0;
  let embeddedGraphicsCount = 0;
  const blockIndex = []; // ordered list of { label, text, kind } for client-side manual search

  for (let i = 0; i < body.childNodes.length; i++) {
    const node = body.childNodes[i];
    if (node.nodeType !== 1) continue;

    if (node.localName === "p") {
      paragraphCounter += 1;
      const pModel = extractParagraphModel(node);
      embeddedGraphicsCount += pModel.embeddedGraphics;

      if (pModel.hasPageBreakBefore) {
        currentItems.push({ kind: "page_break" });
      }
      if (pModel.fullText.trim() || pModel.embeddedGraphics > 0) {
        const label = `Párrafo ${paragraphCounter}`;
        currentItems.push({
          kind: "paragraph",
          label,
          model: pModel,
        });
        if (pModel.fullText.trim()) {
          blockIndex.push({ label, text: pModel.fullText, kind: "paragraph" });
        }
      }
      if (pModel.hasPageBreakInside) {
        currentItems.push({ kind: "page_break" });
      }
      if (pModel.sectPr) {
        sections.push({
          sectionIndex: sections.length + 1,
          sectPr: pModel.sectPr,
          items: currentItems,
        });
        currentItems = [];
      }
    } else if (node.localName === "tbl") {
      tableCounter += 1;
      const rows = [];
      const trNodes = directChildrenByLocal(node, "tr");
      for (let r = 0; r < trNodes.length; r++) {
        const tcNodes = directChildrenByLocal(trNodes[r], "tc");
        const cells = [];
        for (let c = 0; c < tcNodes.length; c++) {
          const cellPs = directChildrenByLocal(tcNodes[c], "p");
          const cellLabel = `Tabla ${tableCounter} (Fila ${r + 1}, Col ${c + 1})`;
          const cellParas = cellPs
            .map((cp) => extractParagraphModel(cp))
            .filter((m) => {
              embeddedGraphicsCount += m.embeddedGraphics;
              return m.fullText.trim() || m.embeddedGraphics > 0;
            });
          cells.push({ label: cellLabel, paragraphs: cellParas });
          const cellText = cellParas.map((p) => p.fullText).join(" ").trim();
          if (cellText) {
            blockIndex.push({ label: cellLabel, text: cellText, kind: "table_cell" });
          }
        }
        rows.push(cells);
      }
      currentItems.push({ kind: "table", tableIndex: tableCounter, rows });
    } else if (node.localName === "sectPr") {
      sections.push({
        sectionIndex: sections.length + 1,
        sectPr: node,
        items: currentItems,
      });
      currentItems = [];
    }
  }
  if (currentItems.length > 0 || sections.length === 0) {
    sections.push({ sectionIndex: sections.length + 1, sectPr: null, items: currentItems });
  }

  let prevHeaderText = "";
  let prevFooterText = "";
  sections.forEach((sec) => {
    const refs = getSectHeaderFooterRefs(sec.sectPr);
    if (refs.header && relsMap.has(refs.header) && entries.has(relsMap.get(refs.header))) {
      sec.headerText = extractHeaderFooterText(entries.get(relsMap.get(refs.header)));
      prevHeaderText = sec.headerText;
    } else {
      sec.headerText = prevHeaderText;
    }
    if (refs.footer && relsMap.has(refs.footer) && entries.has(relsMap.get(refs.footer))) {
      sec.footerText = extractHeaderFooterText(entries.get(relsMap.get(refs.footer)));
      prevFooterText = sec.footerText;
    } else {
      sec.footerText = prevFooterText;
    }
    sec.headerLabel = `Encabezado Sección ${sec.sectionIndex}`;
    sec.footerLabel = `Pie de Página Sección ${sec.sectionIndex}`;
    if (sec.headerText) blockIndex.push({ label: sec.headerLabel, text: sec.headerText, kind: "header" });
    if (sec.footerText) blockIndex.push({ label: sec.footerLabel, text: sec.footerText, kind: "footer" });
  });

  // Special elements matching DOCXEngine._extra_texts order (shared counter)
  const extras = [];
  let extraCounter = 0;

  const txbxNodes = docDom.getElementsByTagNameNS(W_NS, "txbxContent");
  for (let i = 0; i < txbxNodes.length; i++) {
    const tps = txbxNodes[i].getElementsByTagNameNS(W_NS, "p");
    for (let j = 0; j < tps.length; j++) {
      const m = extractParagraphModel(tps[j]);
      if (m.fullText.trim()) {
        extraCounter += 1;
        const label = `Cuadro de texto ${extraCounter}`;
        extras.push({ kind: "textbox", label, text: m.fullText.trim(), runs: m.runs });
        blockIndex.push({ label, text: m.fullText.trim(), kind: "textbox" });
      }
    }
  }

  for (const [partName, xmlStr] of entries.entries()) {
    const match = partName.match(/^word\/(footnotes|endnotes|comments)\.xml$/);
    if (!match) continue;
    const partKind = match[1];
    const kindLabel = { footnotes: "Nota al pie", endnotes: "Nota final", comments: "Comentario" }[partKind];
    const pDom = parseXmlSafe(xmlStr);
    if (!pDom) continue;
    const ps = pDom.getElementsByTagNameNS(W_NS, "p");
    for (let i = 0; i < ps.length; i++) {
      const m = extractParagraphModel(ps[i]);
      if (m.fullText.trim()) {
        extraCounter += 1;
        const label = `${kindLabel} ${extraCounter}`;
        extras.push({ kind: partKind, label, text: m.fullText.trim(), runs: m.runs });
        blockIndex.push({ label, text: m.fullText.trim(), kind: partKind });
      }
    }
  }

  const now = typeof performance !== "undefined" ? performance.now() : Date.now();
  return {
    sections,
    extras,
    blockIndex,
    tableCount: tableCounter,
    paragraphCount: paragraphCounter,
    embeddedGraphicsCount,
    hasMediaImages: unpacked.hasMediaImages,
    hasChartsOrDiagrams: unpacked.hasChartsOrDiagrams,
    parseMs: Number((now - t0).toFixed(2)),
  };
}

function categoryColorClass(category) {
  if (category === "PERSON" || category === "USERNAME") return "hl-cat-person";
  if (category === "ECUADOR_CEDULA" || category === "ECUADOR_RUC" || category === "PASSPORT") return "hl-cat-id";
  if (category === "EMAIL" || category === "PHONE" || category === "ADDRESS" || category === "IP_ADDRESS") return "hl-cat-contact";
  if (category === "CREDIT_CARD" || category === "BANK_ACCOUNT" || category === "FINANCIAL_DATA") return "hl-cat-finance";
  if (category === "MEDICAL_DATA") return "hl-cat-medical";
  return "hl-cat-default";
}

function renderHighlightedRuns(container, runs, blockEntities, activeEntityId, onClick) {
  const fullText = runs.map((r) => r.text).join("");
  if (!blockEntities || blockEntities.length === 0) {
    runs.forEach((r) => {
      if (r.refType) {
        container.appendChild(el("sup", "docx-note-ref", `[${r.refId}]`));
        return;
      }
      const span = document.createElement("span");
      span.textContent = r.text;
      if (r.bold) span.classList.add("docx-run-bold");
      if (r.italic) span.classList.add("docx-run-italic");
      if (r.underline) span.classList.add("docx-run-underline");
      container.appendChild(span);
    });
    return;
  }

  const hayLower = fullText.toLowerCase();
  const spans = [];
  const sorted = blockEntities.slice().sort((a, b) => (b.entity.original_text || "").length - (a.entity.original_text || "").length);

  for (let i = 0; i < sorted.length; i++) {
    const item = sorted[i];
    const ent = item.entity;
    const needle = String(ent.original_text || "").trim();
    if (!needle) continue;
    const nLow = needle.toLowerCase();
    let idx = hayLower.indexOf(nLow);
    while (idx !== -1) {
      const start = idx;
      const end = idx + needle.length;
      const overlaps = spans.some((s) => start < s.end && end > s.start);
      if (!overlaps) {
        spans.push({ start, end, entity: ent, isManualApprox: Boolean(item.isManualApprox) });
        if (!item.matchAll) break;
      }
      idx = hayLower.indexOf(nLow, idx + 1);
    }
  }
  spans.sort((a, b) => a.start - b.start);

  let offset = 0;
  let spanIdx = 0;
  let activeBtn = null;
  let activeSpanEnd = -1;

  for (let i = 0; i < runs.length; i++) {
    const r = runs[i];
    if (r.refType) {
      container.appendChild(el("sup", "docx-note-ref", `[${r.refId}]`));
      continue;
    }
    const text = r.text;
    let localPos = 0;

    while (localPos < text.length) {
      const globalPos = offset + localPos;

      while (spanIdx < spans.length && spans[spanIdx].end <= globalPos) {
        spanIdx += 1;
      }
      if (activeBtn && globalPos >= activeSpanEnd) {
        activeBtn = null;
        activeSpanEnd = -1;
      }

      const curSpan = spanIdx < spans.length ? spans[spanIdx] : null;
      let chunkEndLocal = text.length;

      if (activeBtn) {
        chunkEndLocal = Math.min(text.length, activeSpanEnd - offset);
      } else if (curSpan && curSpan.start === globalPos) {
        const ent = curSpan.entity;
        activeBtn = document.createElement("button");
        activeBtn.type = "button";
        const cls = [
          "docx-highlight",
          categoryColorClass(ent.category),
          ent.selected ? "is-selected" : "is-excluded",
        ];
        if (ent.id === activeEntityId) cls.push("is-active");
        if (curSpan.isManualApprox) cls.push("is-manual-visual");
        activeBtn.className = cls.join(" ");
        activeBtn.dataset.entityId = ent.id;
        const statusLabel = ent.selected ? "Incluida" : "Excluida";
        const approxNote = curSpan.isManualApprox ? " (localización visual aproximada)" : "";
        activeBtn.title = `${ent.original_text} · ${statusLabel}${approxNote}`;
        activeBtn.setAttribute("aria-label", `Ir a variable ${ent.original_text}, estado ${statusLabel}${approxNote}`);
        if (typeof onClick === "function") {
          activeBtn.addEventListener("click", () => onClick(ent.id));
        }
        container.appendChild(activeBtn);
        activeSpanEnd = curSpan.end;
        chunkEndLocal = Math.min(text.length, activeSpanEnd - offset);
      } else if (curSpan && curSpan.start > globalPos && curSpan.start < offset + text.length) {
        chunkEndLocal = curSpan.start - offset;
      }

      const sliceText = text.slice(localPos, chunkEndLocal);
      const frag = document.createElement("span");
      frag.textContent = sliceText;
      if (r.bold) frag.classList.add("docx-run-bold");
      if (r.italic) frag.classList.add("docx-run-italic");
      if (r.underline) frag.classList.add("docx-run-underline");
      (activeBtn || container).appendChild(frag);
      localPos = chunkEndLocal;
    }

    offset += text.length;
  }
}

class AnonDocDocxViewerController {
  constructor() {
    this.model = null;
    this.entities = [];
    this.activeEntityId = null;
    this.fontScale = 100; // percentage: 85..140
    this.locatedEntityIds = new Set();
    this.onHighlightClick = null;
    this.onLocalFileReattach = null;
    this.dom = {};
    this._bound = false;
  }

  bindDom() {
    if (this._bound) return;
    this.dom = {
      pdfToolbar: document.getElementById("pdfToolbar"),
      pdfStage: document.getElementById("pdfViewerStage"),
      docxToolbar: document.getElementById("docxToolbar"),
      docxStage: document.getElementById("docxViewerStage"),
      sectionSelect: document.getElementById("docxSectionSelect"),
      btnZoomOut: document.getElementById("docxZoomOut"),
      btnZoomIn: document.getElementById("docxZoomIn"),
      zoomLabel: document.getElementById("docxZoomLabel"),
      emptyState: document.getElementById("pdfEmptyState"),
      emptyTitle: document.getElementById("pdfEmptyTitle"),
      emptyDesc: document.getElementById("pdfEmptyDesc"),
      reattachWrap: document.getElementById("pdfReattachWrap"),
      reattachInput: document.getElementById("pdfReattachInput"),
      reattachBtn: document.getElementById("pdfReattachBtn"),
    };
    if (!this.dom.docxStage) return;
    this._bound = true;

    const self = this;
    if (this.dom.sectionSelect) {
      this.dom.sectionSelect.addEventListener("change", () => {
        const targetId = self.dom.sectionSelect.value;
        if (!targetId || !self.dom.docxStage) return;
        const target = self.dom.docxStage.querySelector(`[data-jump-id="${CSS.escape(targetId)}"]`);
        if (target && typeof target.scrollIntoView === "function") {
          target.scrollIntoView({ behavior: prefersReducedMotion() ? "auto" : "smooth", block: "start" });
        }
      });
    }
    if (this.dom.btnZoomOut) {
      this.dom.btnZoomOut.addEventListener("click", () => self.setFontScale(self.fontScale - 10));
    }
    if (this.dom.btnZoomIn) {
      this.dom.btnZoomIn.addEventListener("click", () => self.setFontScale(self.fontScale + 10));
    }
  }

  setFontScale(pct) {
    this.fontScale = Math.max(85, Math.min(140, Math.round(pct)));
    if (this.dom.docxStage) {
      this.dom.docxStage.style.setProperty("--docx-font-scale", `${this.fontScale}%`);
    }
    if (this.dom.zoomLabel) {
      this.dom.zoomLabel.textContent = `${this.fontScale}%`;
    }
  }

  destroy() {
    this.model = null;
    this.entities = [];
    this.activeEntityId = null;
    this.locatedEntityIds.clear();
    if (this.dom.docxToolbar) this.dom.docxToolbar.hidden = true;
    if (this.dom.docxStage) {
      this.dom.docxStage.hidden = true;
      this.dom.docxStage.replaceChildren();
    }
  }

  showFallbackState(title, description, allowLocalReattach) {
    this.bindDom();
    if (this.dom.pdfToolbar) this.dom.pdfToolbar.hidden = true;
    if (this.dom.pdfStage) this.dom.pdfStage.hidden = true;
    if (this.dom.docxToolbar) this.dom.docxToolbar.hidden = true;
    if (this.dom.docxStage) this.dom.docxStage.hidden = true;
    if (this.dom.emptyState) {
      this.dom.emptyState.hidden = false;
      if (this.dom.emptyTitle) this.dom.emptyTitle.textContent = title || "Vista estructurada no disponible";
      if (this.dom.emptyDesc) this.dom.emptyDesc.textContent = description || "";
      if (this.dom.reattachWrap) this.dom.reattachWrap.hidden = !allowLocalReattach;
      if (this.dom.reattachInput) this.dom.reattachInput.accept = ".docx";
    }
  }

  async loadFile(file) {
    this.bindDom();
    this.destroy();
    if (this.dom.pdfToolbar) this.dom.pdfToolbar.hidden = true;
    if (this.dom.pdfStage) this.dom.pdfStage.hidden = true;

    if (!file) {
      this.showFallbackState(
        "Vista previa local de DOCX no vinculada",
        "La sesión se recuperó desde el servidor, pero por privacidad el documento original no se descarga de vuelta. Puedes vincular el mismo archivo DOCX desde tu equipo para ver su estructura aquí (permanece solo en tu navegador).",
        true
      );
      return false;
    }

    if (this.dom.emptyState) this.dom.emptyState.hidden = true;
    if (this.dom.docxToolbar) this.dom.docxToolbar.hidden = false;
    if (this.dom.docxStage) {
      this.dom.docxStage.hidden = false;
      this.dom.docxStage.replaceChildren(el("div", "pdf-loading-state", "Preparando vista estructurada local del DOCX…"));
    }

    try {
      const bytes = new Uint8Array(await file.arrayBuffer());
      this.model = await parseDocxStructured(bytes);
      this.setFontScale(100);
      this._populateJumpMenu();
      this.render();
      return true;
    } catch (_) {
      this.showFallbackState(
        "No se pudo mostrar la vista estructurada del DOCX",
        "El documento sigue completamente operativo para revisar, editar, excluir o anonimizar detecciones desde el panel de variables.",
        false
      );
      return false;
    }
  }

  _populateJumpMenu() {
    if (!this.dom.sectionSelect || !this.model) return;
    const opts = [];
    this.model.sections.forEach((sec) => {
      const o = document.createElement("option");
      o.value = `section-${sec.sectionIndex}`;
      o.textContent = this.model.sections.length > 1 ? `Sección ${sec.sectionIndex}` : "Documento principal";
      opts.push(o);
    });
    if (this.model.extras.length > 0) {
      const o = document.createElement("option");
      o.value = "extras";
      o.textContent = `Elementos especiales (${this.model.extras.length})`;
      opts.push(o);
    }
    this.dom.sectionSelect.replaceChildren(...opts);
  }

  setReviewContext(entities, activeEntityId) {
    this.entities = Array.isArray(entities) ? entities : [];
    if (activeEntityId !== undefined) {
      this.activeEntityId = activeEntityId;
    }
    if (this.model) {
      this.render();
    }
  }

  setActiveEntityId(entityId) {
    this.activeEntityId = entityId || null;
    if (!this.dom.docxStage) return;
    this.dom.docxStage.querySelectorAll(".docx-highlight").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.entityId === this.activeEntityId);
    });
  }

  isEntityLocated(entityId) {
    return this.locatedEntityIds.has(entityId);
  }

  /**
   * Client-side visual locator for user-added/edited manual detections across
   * extracted DOCX structural blocks (never alters backend data).
   */
  locateManualTextInDocx(searchText) {
    if (!this.model) return { status: "unavailable", matches: [] };
    const needle = String(searchText || "").trim();
    if (!needle) return { status: "empty", matches: [] };
    const low = needle.toLowerCase();
    const matches = [];

    for (let i = 0; i < this.model.blockIndex.length; i++) {
      const blk = this.model.blockIndex[i];
      const hay = blk.text.toLowerCase();
      let idx = hay.indexOf(low);
      while (idx !== -1) {
        matches.push({
          page: blk.label,
          label: blk.label,
          snippet: blk.text.slice(Math.max(0, idx - 25), Math.min(blk.text.length, idx + needle.length + 35)).trim(),
          isVisualApproximation: true,
        });
        idx = hay.indexOf(low, idx + Math.max(1, low.length));
      }
    }

    if (matches.length === 0) return { status: "not_found", matches: [] };
    if (matches.length === 1) return { status: "found", matches };
    return { status: "ambiguous", matches };
  }

  _buildBlockEntityMap() {
    const byLabel = new Map();
    const push = (label, entry) => {
      if (!label) return;
      if (!byLabel.has(label)) byLabel.set(label, []);
      byLabel.get(label).push(entry);
    };

    for (let i = 0; i < this.entities.length; i++) {
      const ent = this.entities[i];
      if (!ent || ent._replacedById) continue;

      if (ent.is_manual && Array.isArray(ent._clientMatches) && ent._clientMatches.length > 0) {
        const seenLabels = new Set();
        ent._clientMatches.forEach((m) => {
          if (m.label && !seenLabels.has(m.label)) {
            seenLabels.add(m.label);
            push(m.label, { entity: ent, isManualApprox: true, matchAll: true });
          }
        });
        continue;
      }

      const rawLabel = String(ent.page_or_section || "").trim();
      if (rawLabel && rawLabel !== "Manual") {
        push(rawLabel, { entity: ent, isManualApprox: Boolean(ent.is_manual), matchAll: false });
      }
    }
    return byLabel;
  }

  render() {
    if (!this.model || !this.dom.docxStage) return;
    const byLabel = this._buildBlockEntityMap();
    const frag = document.createDocumentFragment();
    const self = this;
    const handleClick = (id) => {
      self.setActiveEntityId(id);
      if (typeof self.onHighlightClick === "function") self.onHighlightClick(id);
    };

    // Transparent visual-scope notice banner inside structured view
    const notice = el("div", "docx-scope-notice");
    const extraMediaParts = [];
    if (this.model.hasMediaImages || this.model.embeddedGraphicsCount > 0) {
      extraMediaParts.push("imágenes o gráficos incrustados");
    }
    if (this.model.hasChartsOrDiagrams) {
      extraMediaParts.push("diagramas SmartArt o gráficos");
    }
    const mediaSuffix = extraMediaParts.length
      ? ` Este documento contiene ${extraMediaParts.join(" y ")} que no se representan ni analizan por texto.`
      : " Imágenes incrustadas, gráficos, SmartArt y la maquetación exacta de Word (columnas flotantes o paginación tipográfica) no se replican visualmente.";
    notice.textContent =
      "Vista estructurada local: refleja párrafos, tablas, encabezados, pies, secciones, cuadros de texto, notas y comentarios alineados con el análisis." +
      mediaSuffix;
    frag.appendChild(notice);

    this.model.sections.forEach((sec) => {
      const sheet = el("article", "docx-sheet");
      sheet.dataset.jumpId = `section-${sec.sectionIndex}`;

      if (sec.sectionIndex > 1) {
        sheet.appendChild(el("div", "docx-break-divider", `Salto de sección · Sección ${sec.sectionIndex}`));
      }

      if (sec.headerText) {
        const hBox = el("header", "docx-hf-box");
        hBox.dataset.blockLabel = sec.headerLabel;
        hBox.appendChild(el("span", "docx-block-badge", sec.headerLabel));
        const p = el("div", "docx-hf-text");
        renderHighlightedRuns(p, [{ text: sec.headerText }], byLabel.get(sec.headerLabel), this.activeEntityId, handleClick);
        hBox.appendChild(p);
        sheet.appendChild(hBox);
      }

      sec.items.forEach((item) => {
        if (item.kind === "page_break") {
          sheet.appendChild(el("div", "docx-break-divider", "Salto de página"));
          return;
        }
        if (item.kind === "paragraph") {
          const tag = item.model.headingLevel ? `h${Math.min(4, item.model.headingLevel + 1)}` : "p";
          const pEl = el(tag, "docx-paragraph" + (item.model.isList ? " is-list-item" : ""));
          pEl.dataset.blockLabel = item.label;
          renderHighlightedRuns(pEl, item.model.runs, byLabel.get(item.label), this.activeEntityId, handleClick);
          if (item.model.embeddedGraphics > 0) {
            pEl.appendChild(el(
              "span",
              "docx-media-placeholder",
              item.model.embeddedGraphics > 1
                ? `[${item.model.embeddedGraphics} elementos gráficos incrustados no analizados]`
                : "[Imagen o gráfico incrustado no analizado]"
            ));
          }
          sheet.appendChild(pEl);
          return;
        }
        if (item.kind === "table") {
          const wrap = el("div", "docx-table-wrap");
          const tbl = el("table", "docx-table");
          const tbody = document.createElement("tbody");
          item.rows.forEach((rowCells, rIdx) => {
            const tr = document.createElement("tr");
            rowCells.forEach((cell) => {
              const cellEl = document.createElement(rIdx === 0 ? "th" : "td");
              cellEl.dataset.blockLabel = cell.label;
              cell.paragraphs.forEach((cp) => {
                const div = document.createElement("div");
                renderHighlightedRuns(div, cp.runs, byLabel.get(cell.label), this.activeEntityId, handleClick);
                if (cp.embeddedGraphics > 0) {
                  div.appendChild(el("span", "docx-media-placeholder", "[Gráfico incrustado]"));
                }
                cellEl.appendChild(div);
              });
              tr.appendChild(cellEl);
            });
            tbody.appendChild(tr);
          });
          tbl.appendChild(tbody);
          wrap.appendChild(tbl);
          sheet.appendChild(wrap);
        }
      });

      if (sec.footerText) {
        const fBox = el("footer", "docx-hf-box");
        fBox.dataset.blockLabel = sec.footerLabel;
        fBox.appendChild(el("span", "docx-block-badge", sec.footerLabel));
        const p = el("div", "docx-hf-text");
        renderHighlightedRuns(p, [{ text: sec.footerText }], byLabel.get(sec.footerLabel), this.activeEntityId, handleClick);
        fBox.appendChild(p);
        sheet.appendChild(fBox);
      }

      frag.appendChild(sheet);
    });

    if (this.model.extras.length > 0) {
      const extraSec = el("section", "docx-sheet docx-extras-sheet");
      extraSec.dataset.jumpId = "extras";
      extraSec.appendChild(el("h3", "docx-extras-heading", "Elementos especiales del documento"));
      this.model.extras.forEach((ex) => {
        const card = el("div", "docx-extra-item");
        card.dataset.blockLabel = ex.label;
        card.appendChild(el("span", "docx-block-badge", ex.label));
        const p = el("p", "docx-paragraph");
        renderHighlightedRuns(
          p,
          ex.runs && ex.runs.length ? ex.runs : [{ text: ex.text }],
          byLabel.get(ex.label),
          this.activeEntityId,
          handleClick
        );
        card.appendChild(p);
        extraSec.appendChild(card);
      });
      frag.appendChild(extraSec);
    }

    this.dom.docxStage.replaceChildren(frag);

    this.locatedEntityIds.clear();
    this.dom.docxStage.querySelectorAll(".docx-highlight[data-entity-id]").forEach((btn) => {
      this.locatedEntityIds.add(btn.dataset.entityId);
    });
  }

  /**
   * Navigates smoothly to the exact highlight for `entity` inside the structured DOCX view.
   * Never invents a location: returns `{ located: false }` when no highlight exists.
   */
  focusEntity(entity, matchIdx) {
    if (!this.model || !this.dom.docxStage || !entity) {
      return { located: false, reason: "no_docx" };
    }
    this.setActiveEntityId(entity.id);
    const matches = this.dom.docxStage.querySelectorAll(
      `.docx-highlight[data-entity-id="${CSS.escape(entity.id)}"]`
    );
    const idx = typeof matchIdx === "number" ? matchIdx : (entity._activeClientMatchIdx || 0);
    const target = matches[idx] || matches[0] || null;
    if (!target) {
      return { located: false, reason: "not_in_dom" };
    }
    target.scrollIntoView({
      behavior: prefersReducedMotion() ? "auto" : "smooth",
      block: "center",
      inline: "nearest",
    });
    target.classList.remove("is-pulsing");
    void target.offsetWidth;
    target.classList.add("is-pulsing");
    return { located: true, count: matches.length };
  }
}

globalThis.AnonDocDocxViewer = new AnonDocDocxViewerController();
if (typeof document !== "undefined" && typeof document.dispatchEvent === "function" && typeof CustomEvent === "function") {
  document.dispatchEvent(new CustomEvent("anondoc:docxviewer-ready"));
}
