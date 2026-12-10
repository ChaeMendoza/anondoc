/**
 * AnonDoc v2.0 - Client Application Engine
 * Minimalist, Vanilla JS, Zero external dependencies.
 */

// Application State
const PENDING_JOB_STORAGE_KEY = "anondoc_pending_job";

const state = {
  currentJobId: null,
  accessToken: null,
  currentFilename: "",
  currentFormat: "",
  entities: [],
  categories: [],
  selectedFile: null,
  busy: false,
  partial: false,
  activeEngines: [],
  degradedEngines: [],
  ollamaEnabled: false,
  semanticEnabled: false,
  visualRedactionBlocked: false,
  ocrSummary: null,
  elapsedTimerId: null,
  recoveryPollTimerId: null,
  // Defaults; replaced by the limits the backend publishes in /api/v1/health.
  limits: { maxBytes: 25 * 1024 * 1024, extensions: [".pdf", ".docx"] },
  activeCategoryFilter: "ALL",
  activeConfidenceFilter: "ALL"
};

// Persists ONLY ephemeral job coordinates (never document text or PII) to allow recovery after network drops.
function savePendingJob() {
  if (!state.currentJobId || !state.accessToken) return;
  try {
    sessionStorage.setItem(PENDING_JOB_STORAGE_KEY, JSON.stringify({
      jobId: state.currentJobId,
      accessToken: state.accessToken,
      filename: state.currentFilename,
      format: state.currentFormat
    }));
  } catch (_) {
    // sessionStorage may be unavailable in restricted contexts
  }
}

function loadPendingJob() {
  try {
    const raw = sessionStorage.getItem(PENDING_JOB_STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed.jobId === "string" && typeof parsed.accessToken === "string") {
      return parsed;
    }
  } catch (_) {
    // ignore malformed storage
  }
  return null;
}

function clearPendingJob() {
  if (state.recoveryPollTimerId) {
    clearTimeout(state.recoveryPollTimerId);
    state.recoveryPollTimerId = null;
  }
  try {
    sessionStorage.removeItem(PENDING_JOB_STORAGE_KEY);
  } catch (_) {
    // ignore
  }
}

function formatElapsed(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return `Tiempo transcurrido: ${s} s`;
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return `Tiempo transcurrido: ${m} min ${rem} s`;
}

function stopElapsedTimer() {
  if (state.elapsedTimerId) {
    clearInterval(state.elapsedTimerId);
    state.elapsedTimerId = null;
  }
}

function startElapsedTimer(targetEl) {
  stopElapsedTimer();
  const startedAt = Date.now();
  if (targetEl) targetEl.textContent = formatElapsed(0);
  state.elapsedTimerId = setInterval(() => {
    if (targetEl) targetEl.textContent = formatElapsed((Date.now() - startedAt) / 1000);
  }, 1000);
}

// Every job request carries the secret access token issued at upload.
function authFetch(url, options = {}) {
  const headers = Object.assign({}, options.headers, { Authorization: `Bearer ${state.accessToken}` });
  return fetch(url, Object.assign({}, options, { headers }));
}

// User-facing text only: the backend never returns paths or traces, and we never echo raw bodies.
async function errorMessage(res, fallback) {
  if (res.status === 404) return "La sesión expiró o fue eliminada. Cargue el documento nuevamente.";
  if (res.status === 429) return "Demasiadas solicitudes. Espere un momento e intente de nuevo.";
  try {
    const err = await res.json();
    if (typeof err.detail === "string" && err.detail) return err.detail;
  } catch (_) {
    // non-JSON body: fall through
  }
  if (res.status >= 500) return "El servidor no pudo completar la operación. Intente de nuevo más tarde.";
  return fallback;
}

const STEP_LABELS = { pending: "Pendiente", processing: "Procesando", completed: "Completado", error: "Error" };

function setStep(step, status) {
  const li = document.querySelector(`#pipeline [data-step="${step}"]`);
  if (!li) return;
  li.dataset.status = status;
  li.querySelector(".step-state").textContent = STEP_LABELS[status];
}

function resetPipeline() {
  ["upload", "analyze", "review", "anonymize", "download"].forEach(s => setStep(s, "pending"));
}

function showMessage(el, text) {
  el.textContent = text || "";
  el.hidden = !text;
}

function setBusy(flag) {
  state.busy = flag;
  [
    btnStart,
    btnClearFile,
    btnReanalyze,
    btnDownload,
    btnBackToUpload,
    btnReset,
    btnSelectAll,
    btnDeselectAll,
    btnAddManual,
    btnRecoverResult,
    btnDiscardRecovery,
    masterCheckbox,
    categoryFilter,
    confidenceFilter
  ].forEach(ctrl => {
    if (ctrl) ctrl.disabled = flag;
  });
  entitiesTableBody.querySelectorAll(".entity-chk, [data-delete-id]").forEach(ctrl => {
    ctrl.disabled = flag;
  });
  btnExecuteAnonymization.disabled = flag || state.visualRedactionBlocked;
  btnStart.textContent = flag ? "Procesando..." : "Cargar y analizar";
  btnReanalyze.textContent = flag ? "Analizando..." : "Reintentar análisis";
}

function formatBytes(n) {
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  if (n >= 1024) return `${Math.round(n / 1024)} KB`;
  return `${n} B`;
}

// DOM Elements
const uploadSection = document.getElementById("uploadSection");
const reviewSection = document.getElementById("reviewSection");
const resultSection = document.getElementById("resultSection");

const dropZone = document.getElementById("dropZone");
const fileInput = document.getElementById("fileInput");
const uploadProgress = document.getElementById("uploadProgress");
const progressText = document.getElementById("progressText");
const progressElapsed = document.getElementById("progressElapsed");
const progressHint = document.getElementById("progressHint");
const recoveryBox = document.getElementById("recoveryBox");
const recoveryMessage = document.getElementById("recoveryMessage");
const btnRecoverResult = document.getElementById("btnRecoverResult");
const btnDiscardRecovery = document.getElementById("btnDiscardRecovery");
const uploadError = document.getElementById("uploadError");
const fileCard = document.getElementById("fileCard");
const fileName = document.getElementById("fileName");
const fileFormat = document.getElementById("fileFormat");
const fileSize = document.getElementById("fileSize");
const btnStart = document.getElementById("btnStart");
const btnClearFile = document.getElementById("btnClearFile");
const reviewProgress = document.getElementById("reviewProgress");
const reviewProgressText = document.getElementById("reviewProgressText");
const reviewProgressElapsed = document.getElementById("reviewProgressElapsed");
const partialBanner = document.getElementById("partialBanner");
const partialMessage = document.getElementById("partialMessage");
const ollamaDegradedBanner = document.getElementById("ollamaDegradedBanner");
const ollamaDegradedMessage = document.getElementById("ollamaDegradedMessage");
const btnReanalyze = document.getElementById("btnReanalyze");
const visualRedactionBanner = document.getElementById("visualRedactionBanner");
const visualRedactionMessage = document.getElementById("visualRedactionMessage");
const visualReadyBanner = document.getElementById("visualReadyBanner");
const visualReadyMessage = document.getElementById("visualReadyMessage");
const ocrSummaryPanel = document.getElementById("ocrSummaryPanel");
const ocrSummaryChips = document.getElementById("ocrSummaryChips");
const ocrPagesList = document.getElementById("ocrPagesList");
const limitationsBox = document.getElementById("limitationsBox");
const limitationsList = document.getElementById("limitationsList");
const reviewError = document.getElementById("reviewError");
const categorySummary = document.getElementById("categorySummary");
const partialAckRow = document.getElementById("partialAckRow");
const partialAck = document.getElementById("partialAck");
const resIcon = document.getElementById("resIcon");
const resTitle = document.getElementById("resTitle");
const resLead = document.getElementById("resLead");
const resPartial = document.getElementById("resPartial");
const resError = document.getElementById("resError");

const docTitle = document.getElementById("docTitle");
const docMeta = document.getElementById("docMeta");
const chipTotal = document.getElementById("chipTotal");
const chipHigh = document.getElementById("chipHigh");
const chipMed = document.getElementById("chipMed");
const chipLow = document.getElementById("chipLow");

const masterCheckbox = document.getElementById("masterCheckbox");
const entitiesTableBody = document.getElementById("entitiesTableBody");
const categoryFilter = document.getElementById("categoryFilter");
const confidenceFilter = document.getElementById("confidenceFilter");

const btnSelectAll = document.getElementById("btnSelectAll");
const btnDeselectAll = document.getElementById("btnDeselectAll");
const btnAddManual = document.getElementById("btnAddManual");
const manualCardHint = document.getElementById("manualCardHint");
const manualText = document.getElementById("manualText");
const manualCategory = document.getElementById("manualCategory");

function formatPageList(pages, maxListed = 12) {
  if (!Array.isArray(pages) || pages.length === 0) return "";
  if (pages.length <= maxListed) return pages.join(", ");
  return `${pages.slice(0, maxListed).join(", ")} ... (+${pages.length - maxListed} más)`;
}

const btnExecuteAnonymization = document.getElementById("btnExecuteAnonymization");
const customPlaceholder = document.getElementById("customPlaceholder");

const btnBackToUpload = document.getElementById("btnBackToUpload");
const btnReset = document.getElementById("btnReset");
const btnDownload = document.getElementById("btnDownload");
const resStrategy = document.getElementById("resStrategy");
const resMode = document.getElementById("resMode");
const resCount = document.getElementById("resCount");
const resVerification = document.getElementById("resVerification");
const resWarnings = document.getElementById("resWarnings");

// Category Translations / Labels
const CATEGORY_LABELS = {
  PERSON: "Persona / Nombre",
  ECUADOR_CEDULA: "Cédula",
  ECUADOR_RUC: "RUC",
  PASSPORT: "Pasaporte",
  EMAIL: "Correo",
  PHONE: "Teléfono",
  CREDIT_CARD: "Tarjeta Pago",
  BANK_ACCOUNT: "Cta Bancaria",
  DATE_OF_BIRTH: "Fecha Nacimiento",
  IP_ADDRESS: "Dirección IP",
  VEHICLE_PLATE: "Placa Vehicular",
  ADDRESS: "Dirección",
  USERNAME: "Usuario",
  MEDICAL_DATA: "Dato Médico",
  FINANCIAL_DATA: "Dato Financiero"
};

// Event Listeners: File Upload
dropZone.addEventListener("click", () => { if (!state.busy) fileInput.click(); });
dropZone.addEventListener("keydown", (e) => {
  if ((e.key === "Enter" || e.key === " ") && !state.busy) {
    e.preventDefault();
    fileInput.click();
  }
});

dropZone.addEventListener("dragover", (e) => {
  e.preventDefault();
  dropZone.classList.add("dragover");
});

dropZone.addEventListener("dragleave", () => {
  dropZone.classList.remove("dragover");
});

dropZone.addEventListener("drop", (e) => {
  e.preventDefault();
  dropZone.classList.remove("dragover");
  if (state.busy) return;
  if (e.dataTransfer.files.length > 1) {
    showMessage(uploadError, "Se procesa un solo documento a la vez. Suelte únicamente un archivo.");
    return;
  }
  if (e.dataTransfer.files.length === 1) selectFile(e.dataTransfer.files[0]);
});

fileInput.addEventListener("change", (e) => {
  if (e.target.files.length > 0) selectFile(e.target.files[0]);
  fileInput.value = "";
});

btnBackToUpload.addEventListener("click", resetToUpload);
btnReset.addEventListener("click", resetToUpload);
btnClearFile.addEventListener("click", clearSelectedFile);
btnStart.addEventListener("click", startAnalysis);
btnReanalyze.addEventListener("click", reanalyze);
btnRecoverResult.addEventListener("click", () => recoverExistingAnalysis(false));
btnDiscardRecovery.addEventListener("click", () => {
  if (state.busy) return;
  recoveryBox.hidden = true;
  resetToUpload();
});

// Informational only: the server re-validates size, extension and real content on every upload.
async function loadLimits() {
  try {
    const res = await fetch("/api/v1/health");
    if (res.ok) {
      const h = await res.json();
      if (h.max_file_size_bytes > 0) state.limits.maxBytes = h.max_file_size_bytes;
      if (Array.isArray(h.allowed_extensions) && h.allowed_extensions.length) state.limits.extensions = h.allowed_extensions;
      state.ollamaEnabled = !!h.ollama_enabled;
      state.semanticEnabled = !!h.semantic_engine_enabled;
    }
  } catch (_) {
    // keep defaults
  }
  document.getElementById("maxSize").textContent = formatBytes(state.limits.maxBytes);
  document.getElementById("allowedFormats").textContent =
    state.limits.extensions.map(e => e.replace(".", "").toUpperCase()).join(" y ");
  fileInput.accept = state.limits.extensions.join(",");

  // Non-destructive recovery if a prior analysis was interrupted by a refresh or transient network drop
  const pending = loadPendingJob();
  if (pending && !state.currentJobId) {
    state.currentJobId = pending.jobId;
    state.accessToken = pending.accessToken;
    state.currentFilename = pending.filename || "Documento";
    state.currentFormat = pending.format || "pdf";
    recoverExistingAnalysis(true);
  }
}

function selectFile(file) {
  showMessage(uploadError, "");
  const dot = file.name.lastIndexOf(".");
  const ext = dot >= 0 ? file.name.substring(dot).toLowerCase() : "";
  if (!state.limits.extensions.includes(ext)) {
    showMessage(uploadError, `Formato no admitido. Cargue un archivo ${state.limits.extensions.map(e => e.slice(1).toUpperCase()).join(" o ")}.`);
    return;
  }
  if (file.size === 0) {
    showMessage(uploadError, "El archivo está vacío.");
    return;
  }
  if (file.size > state.limits.maxBytes) {
    showMessage(uploadError, `El archivo (${formatBytes(file.size)}) excede el tamaño máximo permitido (${formatBytes(state.limits.maxBytes)}).`);
    return;
  }
  state.selectedFile = file;
  fileName.textContent = file.name;
  fileFormat.textContent = ext.slice(1).toUpperCase();
  fileSize.textContent = formatBytes(file.size);
  fileCard.hidden = false;
  dropZone.hidden = true;
  setStep("upload", "pending");
}

function clearSelectedFile() {
  if (state.busy) return;
  state.selectedFile = null;
  fileCard.hidden = true;
  dropZone.hidden = false;
  showMessage(uploadError, "");
}

function discardServerJob() {
  clearPendingJob();
  if (state.currentJobId && state.accessToken) {
    // Best-effort immediate deletion of the server-side job.
    authFetch(`/api/v1/documents/${state.currentJobId}`, { method: "DELETE" }).catch(() => {});
  }
  state.currentJobId = null;
  state.accessToken = null;
}

function isRecoverableAnalyzeStatus(status) {
  return status === 409 || status === 502 || status === 503 || status === 504;
}

function analyzeOperationDescription() {
  if (state.ollamaEnabled) {
    return "Analizando documento (extracción, detección y análisis contextual opcional con Ollama)...";
  }
  return "Analizando documento (extracción de texto y detección de información sensible)...";
}

function showRecoveryPrompt(msg) {
  recoveryMessage.textContent = msg;
  recoveryBox.hidden = false;
  dropZone.hidden = true;
  fileCard.hidden = true;
}

// Queries the EXISTING server job without creating a new job or deleting the in-flight one.
async function recoverExistingAnalysis(isAutoPoll, attempt = 0, fromActiveOp = false) {
  if (!state.currentJobId || !state.accessToken) return;
  if (state.busy && !isAutoPoll && !fromActiveOp) return;

  if (!isAutoPoll) {
    setBusy(true);
    showMessage(uploadError, "");
    recoveryBox.hidden = true;
    uploadProgress.hidden = false;
    progressText.textContent = "Consultando el estado del análisis existente en el servidor...";
    progressHint.hidden = true;
    if (!state.elapsedTimerId) startElapsedTimer(progressElapsed);
  }

  try {
    const res = await authFetch(`/api/v1/documents/${state.currentJobId}/analysis`);
    if (res.status === 404) {
      clearPendingJob();
      state.currentJobId = null;
      state.accessToken = null;
      recoveryBox.hidden = true;
      uploadProgress.hidden = true;
      stopElapsedTimer();
      setBusy(false);
      dropZone.hidden = !!state.selectedFile;
      fileCard.hidden = !state.selectedFile;
      if (!isAutoPoll) {
        showMessage(uploadError, "La sesión del análisis expiró o ya no está disponible en el servidor. Cargue el documento nuevamente.");
      }
      return;
    }
    if (!res.ok) {
      throw new Error(await errorMessage(res, "No se pudo consultar el resultado del análisis."));
    }

    const data = await res.json();
    if (data.status === "ANALYZED" || data.status === "REVIEW_REQUIRED") {
      clearPendingJob();
      recoveryBox.hidden = true;
      uploadProgress.hidden = true;
      stopElapsedTimer();
      setStep("upload", "completed");
      setStep("analyze", "completed");
      setBusy(false);
      renderReviewView(data);
      return;
    }

    if (data.status === "ANALYZING") {
      setStep("upload", "completed");
      setStep("analyze", "processing");
      recoveryBox.hidden = true;
      uploadProgress.hidden = false;
      dropZone.hidden = true;
      fileCard.hidden = true;
      progressText.textContent = "El análisis continúa ejecutándose en el servidor. Esperando resultado...";
      if (state.ollamaEnabled) {
        progressHint.textContent = "Ollama está habilitado: el análisis contextual en CPU puede tardar varios segundos.";
        progressHint.hidden = false;
      }
      if (!state.elapsedTimerId) startElapsedTimer(progressElapsed);
      if (attempt < 60) {
        state.recoveryPollTimerId = setTimeout(() => recoverExistingAnalysis(true, attempt + 1), 3000);
      } else {
        stopElapsedTimer();
        uploadProgress.hidden = true;
        setBusy(false);
        showRecoveryPrompt(
          "El análisis sigue ejecutándose en el servidor. Pulse «Recuperar resultado» en unos segundos para comprobar si ya finalizó."
        );
      }
      return;
    }

    // UPLOADED / FAILED / other non-ready state: let user decide cleanly without data loss
    stopElapsedTimer();
    uploadProgress.hidden = true;
    setBusy(false);
    showRecoveryPrompt(
      "El documento permanece cargado en el servidor, pero el análisis no concluyó. Puede intentar recuperar el resultado o cancelar para iniciar nuevamente."
    );
  } catch (_) {
    stopElapsedTimer();
    uploadProgress.hidden = true;
    setBusy(false);
    showRecoveryPrompt(
      "Se perdió la conexión con el servidor mientras se procesaba el documento. El análisis puede haber finalizado correctamente en el servidor: pulse «Recuperar resultado» para verificar sin volver a cargar el archivo."
    );
  }
}

// Upload & Analysis Pipeline. Steps reflect real backend calls only: no simulated progress.
async function startAnalysis() {
  if (state.busy || !state.selectedFile) return;
  setBusy(true);
  showMessage(uploadError, "");
  recoveryBox.hidden = true;
  resetPipeline();
  uploadProgress.hidden = false;
  fileCard.hidden = true;
  startElapsedTimer(progressElapsed);

  const formData = new FormData();
  formData.append("file", state.selectedFile);
  let step = "upload";
  let keepForRecovery = false;

  try {
    setStep("upload", "processing");
    progressText.textContent = "Cargando e inspeccionando el documento...";
    progressHint.hidden = true;
    const uploadRes = await fetch("/api/v1/documents", { method: "POST", body: formData });
    if (!uploadRes.ok) throw new Error(await errorMessage(uploadRes, "No se pudo cargar el documento."));

    const uploadData = await uploadRes.json();
    state.currentJobId = uploadData.job_id;
    state.accessToken = uploadData.access_token;
    state.currentFilename = uploadData.filename;
    state.currentFormat = uploadData.format;
    savePendingJob();
    setStep("upload", "completed");

    step = "analyze";
    setStep("analyze", "processing");
    progressText.textContent = analyzeOperationDescription();
    if (state.ollamaEnabled) {
      progressHint.textContent =
        "Ollama está habilitado: esta operación puede tardar más en CPU. Si Ollama no responde, el análisis continuará con los demás motores.";
      progressHint.hidden = false;
    }

    let analyzeRes;
    try {
      analyzeRes = await authFetch(`/api/v1/documents/${state.currentJobId}/analyze`, { method: "POST" });
    } catch (_) {
      // Network interruption during /analyze: NEVER delete the server job; recover existing result.
      keepForRecovery = true;
      await recoverExistingAnalysis(false, 0, true);
      return;
    }

    if (!analyzeRes.ok) {
      if (isRecoverableAnalyzeStatus(analyzeRes.status)) {
        keepForRecovery = true;
        await recoverExistingAnalysis(false, 0, true);
        return;
      }
      throw new Error(await errorMessage(analyzeRes, "No se pudo completar el análisis."));
    }

    const analysisData = await analyzeRes.json();
    clearPendingJob();
    setStep("analyze", "completed");
    renderReviewView(analysisData);
  } catch (error) {
    setStep(step, "error");
    discardServerJob();
    showMessage(uploadError, error.message);
    fileCard.hidden = !state.selectedFile;
  } finally {
    if (!keepForRecovery) {
      stopElapsedTimer();
      uploadProgress.hidden = true;
      progressHint.hidden = true;
      setBusy(false);
    }
  }
}

async function reanalyze() {
  if (state.busy || !state.currentJobId) return;
  if (!confirm("Se repetirá el análisis y se perderán las ediciones realizadas en esta lista. ¿Continuar?")) return;
  setBusy(true);
  showMessage(reviewError, "");
  reviewProgressText.textContent = analyzeOperationDescription();
  reviewProgress.hidden = false;
  startElapsedTimer(reviewProgressElapsed);
  setStep("analyze", "processing");
  setStep("review", "pending");
  savePendingJob();
  try {
    let res;
    try {
      res = await authFetch(`/api/v1/documents/${state.currentJobId}/analyze`, { method: "POST" });
    } catch (_) {
      // Do not discard job on network drop; try reading existing analysis state.
      const check = await authFetch(`/api/v1/documents/${state.currentJobId}/analysis`);
      if (check.ok) {
        const data = await check.json();
        if (data.status === "ANALYZED" || data.status === "REVIEW_REQUIRED") {
          clearPendingJob();
          setStep("analyze", "completed");
          renderReviewView(data);
          return;
        }
      }
      throw new Error("Se interrumpió la conexión durante el reanálisis. El documento permanece activo; puede reintentar sin perder el trabajo.");
    }
    if (!res.ok) throw new Error(await errorMessage(res, "No se pudo repetir el análisis."));
    clearPendingJob();
    setStep("analyze", "completed");
    renderReviewView(await res.json());
  } catch (error) {
    setStep("analyze", "error");
    showMessage(reviewError, error.message);
  } finally {
    stopElapsedTimer();
    reviewProgress.hidden = true;
    setBusy(false);
  }
}

// Render Review View
const PARTIAL_MESSAGES = {
  busy: "El motor semántico local estaba ocupado con otra solicitud. Solo se aplicaron reglas deterministas; pueden faltar nombres propios y datos contextuales.",
  failed: "La detección semántica falló o excedió el tiempo límite. Solo se aplicaron reglas deterministas; pueden faltar nombres propios y datos contextuales.",
  unavailable: "El motor semántico local no está disponible. Solo se aplicaron reglas deterministas; pueden faltar nombres propios y datos contextuales."
};

const CONFIDENCE_LABELS = { HIGH: "Alta", MEDIUM: "Media", LOW: "Baja" };

const OCR_STATUS_META = {
  digital: { label: "Texto digital", cls: "ocr-status-digital" },
  existing_ocr: { label: "Capa OCR previa", cls: "ocr-status-existing" },
  ocr_processed: { label: "Procesada con OCR", cls: "ocr-status-processed" },
  ocr_low_confidence: { label: "OCR baja confianza", cls: "ocr-status-warning" },
  ocr_required_unavailable: { label: "Requiere OCR (no disponible)", cls: "ocr-status-error" },
  ocr_error: { label: "Error OCR", cls: "ocr-status-error" },
  unreadable: { label: "Imagen ilegible", cls: "ocr-status-error" },
  empty: { label: "Página vacía", cls: "ocr-status-empty" }
};

function renderOcrSummary(summary, blocked, requiresVisual, reviewReasons) {
  state.ocrSummary = summary || null;
  state.visualRedactionBlocked = !!blocked;

  if (state.visualRedactionBlocked) {
    const reasons = Array.isArray(reviewReasons) && reviewReasons.length
      ? reviewReasons.join(" ")
      : "Existen páginas escaneadas que requieren revisión manual previa.";
    visualRedactionMessage.textContent =
      `Este documento requiere revisión manual y no puede anonimizarse automáticamente. ${reasons}`;
    visualRedactionBanner.hidden = false;
    visualReadyBanner.hidden = true;
    visualReadyMessage.textContent = "";
    btnExecuteAnonymization.disabled = true;
    btnExecuteAnonymization.title = "Bloqueado por seguridad: el documento requiere revisión manual.";
  } else if (requiresVisual) {
    const pages = (summary && Array.isArray(summary.scanned_or_visual_pages)) ? summary.scanned_or_visual_pages : [];
    const suffix = pages.length ? ` (${pages.length} pág.: ${formatPageList(pages)})` : "";
    visualRedactionBanner.hidden = true;
    visualRedactionMessage.textContent = "";
    visualReadyMessage.textContent =
      `Las páginas escaneadas o mixtas${suffix} se anonimizarán directamente en sus píxeles con reconstrucción limpia del PDF ` +
      "(eliminando imágenes originales y capas ocultas) y verificación OCR independiente posterior.";
    visualReadyBanner.hidden = false;
    btnExecuteAnonymization.disabled = state.busy;
    btnExecuteAnonymization.title = "";
    if (manualCardHint) {
      manualCardHint.textContent =
        "En páginas escaneadas, el enmascaramiento visual requiere coordenadas OCR; las entradas manuales sin coordenadas se rechazan por seguridad (solo aplican a texto digital).";
    }
  } else {
    visualRedactionBanner.hidden = true;
    visualRedactionMessage.textContent = "";
    visualReadyBanner.hidden = true;
    visualReadyMessage.textContent = "";
    btnExecuteAnonymization.disabled = state.busy;
    btnExecuteAnonymization.title = "";
    if (manualCardHint) {
      manualCardHint.textContent = "¿El motor no detectó algún dato sensible? Agrégalo manualmente:";
    }
  }

  if (!summary || !Array.isArray(summary.pages) || summary.pages.length === 0) {
    ocrSummaryPanel.hidden = true;
    ocrSummaryChips.replaceChildren();
    ocrPagesList.replaceChildren();
    return;
  }

  const chips = [];
  const addChip = (label, count, cls) => {
    if (!count) return;
    const span = el("span", `ocr-chip ${cls}`, `${label}: `);
    span.appendChild(el("strong", "", String(count)));
    chips.push(span);
  };
  addChip("Digital", (summary.digital_pages || []).length, "ocr-status-digital");
  addChip("Digital con imágenes sin analizar", (summary.digital_pages_with_images || []).length, "ocr-status-warning");
  addChip("OCR procesado", (summary.ocr_processed_pages || []).length, "ocr-status-processed");
  addChip("OCR previo", (summary.existing_ocr_pages || []).length, "ocr-status-existing");
  addChip("OCR baja conf.", (summary.ocr_low_confidence_pages || []).length, "ocr-status-warning");
  addChip("Requiere OCR", (summary.ocr_required_unavailable_pages || []).length, "ocr-status-error");
  addChip("Problemas OCR", (summary.ocr_error_pages || []).length + (summary.unreadable_pages || []).length, "ocr-status-error");
  addChip("Vacías", (summary.empty_pages || []).length, "ocr-status-empty");
  ocrSummaryChips.replaceChildren(...chips);

  const items = summary.pages.map(p => {
    const li = document.createElement("li");
    li.className = "ocr-page-item";
    if (p.reason) li.title = p.reason;

    li.appendChild(el("span", "ocr-page-num", `Pág. ${p.page_number}`));
    const meta = OCR_STATUS_META[p.status] || { label: p.status, cls: "ocr-status-empty" };
    li.appendChild(el("span", `ocr-page-badge ${meta.cls}`, meta.label));

    if (typeof p.average_confidence === "number") {
      li.appendChild(el("span", "ocr-page-conf", `${Math.round(p.average_confidence * 100)}%`));
    }
    if (p.requires_ocr && !p.ocr_applied) {
      li.appendChild(el("span", "ocr-page-badge ocr-status-warning", "Requiere OCR"));
    }
    if (p.has_unanalyzed_images) {
      li.appendChild(el("span", "ocr-page-badge ocr-status-warning", "Imágenes sin analizar"));
    }
    if (p.needs_manual_review) {
      li.appendChild(el("span", "badge-review", "Revisión manual"));
    }
    return li;
  });

  ocrPagesList.replaceChildren(...items);
  ocrSummaryPanel.hidden = false;
}

const ENGINE_LABELS = {
  deterministic: "reglas deterministas",
  gliner: "GLiNER",
  semantic: "motor semántico",
  ollama: "Ollama"
};

function formatEngineList(engines) {
  if (!Array.isArray(engines) || engines.length === 0) return "reglas deterministas";
  return engines.map(e => ENGINE_LABELS[e] || e).join(" + ");
}

function renderReviewView(data) {
  clearPendingJob();
  state.entities = data.entities || [];
  state.categories = data.categories_found || [];
  state.partial = !!data.analysis_partial;
  state.activeEngines = Array.isArray(data.active_engines) ? data.active_engines : [];
  state.degradedEngines = Array.isArray(data.degraded_engines) ? data.degraded_engines : [];
  state.activeCategoryFilter = "ALL";
  state.activeConfidenceFilter = "ALL";
  confidenceFilter.value = "ALL";

  docTitle.textContent = state.currentFilename;
  docMeta.textContent = `${state.currentFormat.toUpperCase()} · ${state.entities.length} entidades detectadas`;
  showMessage(reviewError, "");

  // Partial warning banner & ack checkbox apply ONLY when detection engines (e.g. GLiNER) degraded.
  partialBanner.hidden = !state.partial;
  partialMessage.textContent = PARTIAL_MESSAGES[data.partial_reason] || PARTIAL_MESSAGES.unavailable;
  partialAckRow.hidden = !state.partial;
  partialAck.checked = false;

  // Optional Ollama degradation is shown as an informational notice, never as a failed/incomplete analysis.
  const ollamaDegraded = state.degradedEngines.includes("ollama");
  if (ollamaDegraded) {
    ollamaDegradedMessage.textContent =
      `Ollama no estuvo disponible o no completó la revisión contextual. El análisis continuó con ${formatEngineList(state.activeEngines)} y se conservaron todas las detecciones intactas para su revisión.`;
    ollamaDegradedBanner.hidden = false;
  } else {
    ollamaDegradedBanner.hidden = true;
    ollamaDegradedMessage.textContent = "";
  }

  renderOcrSummary(
    data.ocr_summary,
    data.visual_redaction_blocked,
    data.requires_visual_redaction,
    data.review_required_reasons
  );

  // The dedicated banners already summarize partial, Ollama-optional and visual redaction notices.
  const notes = (data.limitations || []).filter(
    l => !l.startsWith("ANÁLISIS PARCIAL")
      && !l.startsWith("DESAMBIGUACIÓN CONTEXTUAL NO DISPONIBLE")
      && !l.startsWith("REVISIÓN REQUERIDA")
      && !l.startsWith("ANONIMIZACIÓN VISUAL ACTIVA")
  );
  limitationsList.replaceChildren(...notes.map(n => {
    const li = document.createElement("li");
    li.textContent = n;
    return li;
  }));
  limitationsBox.hidden = notes.length === 0;

  // Populate Categories Filter
  categoryFilter.innerHTML = '<option value="ALL">Todas las categorías</option>';
  state.categories.forEach(cat => {
    const opt = document.createElement("option");
    opt.value = cat;
    opt.textContent = CATEGORY_LABELS[cat] || cat;
    categoryFilter.appendChild(opt);
  });
  categoryFilter.value = "ALL";

  updateMetrics();
  renderEntitiesTable();

  setStep("review", "processing");
  uploadSection.classList.remove("active");
  resultSection.classList.remove("active");
  reviewSection.classList.add("active");
}

function updateMetrics() {
  chipTotal.textContent = state.entities.length;
  chipHigh.textContent = state.entities.filter(e => e.confidence === "HIGH").length;
  chipMed.textContent = state.entities.filter(e => e.confidence === "MEDIUM").length;
  chipLow.textContent = state.entities.filter(e => e.confidence === "LOW").length;

  const counts = {};
  state.entities.forEach(e => { counts[e.category] = (counts[e.category] || 0) + 1; });
  categorySummary.replaceChildren(...Object.keys(counts).sort().map(cat => {
    const chip = document.createElement("span");
    chip.className = "chip chip-total";
    chip.textContent = `${CATEGORY_LABELS[cat] || cat}: `;
    const n = document.createElement("strong");
    n.textContent = counts[cat];
    chip.appendChild(n);
    return chip;
  }));
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

// Rows are built with textContent only, so document fragments can never inject markup.
function buildEntityRow(entity) {
  const tr = document.createElement("tr");

  const tdChk = document.createElement("td");
  const chk = document.createElement("input");
  chk.type = "checkbox";
  chk.className = "entity-chk";
  chk.dataset.id = entity.id;
  chk.checked = !!entity.selected;
  chk.setAttribute("aria-label", "Incluir en la anonimización");
  tdChk.appendChild(chk);

  const tdCat = document.createElement("td");
  tdCat.appendChild(el("span", "badge-category", CATEGORY_LABELS[entity.category] || entity.category));

  const tdText = document.createElement("td");
  tdText.appendChild(el("div", "cell-entity-text", entity.original_text));
  const ctx = el("div", "cell-context", entity.context);
  ctx.title = entity.context || "";
  tdText.appendChild(ctx);

  const tdOrigin = document.createElement("td");
  if (!entity.is_manual && entity.content_origin === "ocr") {
    const pct = typeof entity.ocr_confidence === "number" ? ` ${Math.round(entity.ocr_confidence * 100)}%` : "";
    const ocrCls = entity.requires_manual_review ? "badge-ocr badge-ocr-warn" : "badge-ocr";
    tdOrigin.appendChild(el("span", ocrCls, `OCR${pct}`));
  }
  tdOrigin.appendChild(el("div", "cell-origin", entity.is_manual ? "Manual" : (entity.validation_details || "—")));

  const tdLoc = el("td", "", entity.page_or_section);

  const tdConf = document.createElement("td");
  tdConf.appendChild(el("span", `badge-confidence ${CONFIDENCE_LABELS[entity.confidence] ? entity.confidence : ""}`,
    CONFIDENCE_LABELS[entity.confidence] || entity.confidence));
  if (!entity.is_manual && (entity.confidence !== "HIGH" || entity.requires_manual_review)) {
    tdConf.appendChild(el("span", "badge-review", "Revisar"));
  }

  const tdAct = document.createElement("td");
  const del = el("button", "btn-danger-icon", "✕");
  del.type = "button";
  del.title = "Eliminar falso positivo";
  del.setAttribute("aria-label", "Eliminar detección");
  del.dataset.deleteId = entity.id;
  tdAct.appendChild(del);

  tr.append(tdChk, tdCat, tdText, tdOrigin, tdLoc, tdConf, tdAct);
  return tr;
}

function syncMasterCheckbox() {
  const total = state.entities.length;
  const selected = state.entities.filter(e => e.selected).length;
  masterCheckbox.checked = total > 0 && selected === total;
  masterCheckbox.indeterminate = selected > 0 && selected < total;
}

function renderEntitiesTable() {
  entitiesTableBody.replaceChildren();

  const filtered = state.entities.filter(e => {
    const matchCat = state.activeCategoryFilter === "ALL" || e.category === state.activeCategoryFilter;
    const matchConf = state.activeConfidenceFilter === "ALL" || e.confidence === state.activeConfidenceFilter;
    return matchCat && matchConf;
  });

  if (filtered.length === 0) {
    const tr = document.createElement("tr");
    const td = el("td", "empty-row", state.entities.length === 0
      ? "No se detectaron entidades. Esto no garantiza que el documento no contenga datos personales: revíselo y agregue detecciones manuales si es necesario."
      : "No se encontraron entidades con los filtros seleccionados.");
    td.colSpan = 7;
    tr.appendChild(td);
    entitiesTableBody.appendChild(tr);
    syncMasterCheckbox();
    return;
  }

  filtered.forEach(entity => entitiesTableBody.appendChild(buildEntityRow(entity)));
  syncMasterCheckbox();
}

entitiesTableBody.addEventListener("change", (e) => {
  const chk = e.target.closest(".entity-chk");
  if (!chk) return;
  const ent = state.entities.find(item => item.id === chk.dataset.id);
  if (ent) ent.selected = chk.checked;
  syncMasterCheckbox();
});

// Global actions
entitiesTableBody.addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-delete-id]");
  if (btn) deleteEntity(btn.dataset.deleteId);
});

function deleteEntity(id) {
  state.entities = state.entities.filter(e => e.id !== id);
  updateMetrics();
  renderEntitiesTable();
}

btnSelectAll.addEventListener("click", () => {
  state.entities.forEach(e => e.selected = true);
  renderEntitiesTable();
});

btnDeselectAll.addEventListener("click", () => {
  state.entities.forEach(e => e.selected = false);
  renderEntitiesTable();
});

masterCheckbox.addEventListener("change", (e) => {
  const isChecked = e.target.checked;
  state.entities.forEach(ent => ent.selected = isChecked);
  renderEntitiesTable();
});

categoryFilter.addEventListener("change", (e) => {
  state.activeCategoryFilter = e.target.value;
  renderEntitiesTable();
});

confidenceFilter.addEventListener("change", (e) => {
  state.activeConfidenceFilter = e.target.value;
  renderEntitiesTable();
});

// Add Manual Entity
btnAddManual.addEventListener("click", () => {
  const text = manualText.value.trim();
  if (!text) {
    showMessage(reviewError, "Ingrese el texto que desea anonimizar.");
    return;
  }
  showMessage(reviewError, "");

  const newEntity = {
    id: "manual_" + Math.random().toString(36).substring(2, 9),
    category: manualCategory.value,
    original_text: text,
    confidence: "HIGH",
    context: "Agregado manualmente por el usuario",
    page_or_section: "Manual",
    selected: true,
    is_manual: true
  };

  state.entities.unshift(newEntity);
  manualText.value = "";
  updateMetrics();
  renderEntitiesTable();
});

// Execute Anonymization
btnExecuteAnonymization.addEventListener("click", async () => {
  if (state.busy) return;
  showMessage(reviewError, "");

  if (state.visualRedactionBlocked) {
    showMessage(
      reviewError,
      "La anonimización está bloqueada porque el documento requiere revisión manual."
    );
    return;
  }

  if (state.partial && !partialAck.checked) {
    showMessage(reviewError, "Debe confirmar que comprende que el análisis fue parcial antes de anonimizar.");
    partialAck.focus();
    return;
  }
  const selectedCount = state.entities.filter(e => e.selected).length;
  if (selectedCount === 0 && !confirm("No ha seleccionado ninguna entidad. ¿Desea generar el documento sin cambios?")) {
    return;
  }

  setBusy(true);
  btnExecuteAnonymization.textContent = "Procesando...";
  reviewProgressText.textContent = "Aplicando anonimización y verificación independiente...";
  reviewProgress.hidden = false;
  startElapsedTimer(reviewProgressElapsed);
  setStep("review", "completed");
  setStep("anonymize", "processing");

  try {
    // 1. Sync the reviewed list; anonymizing a stale list would ignore the user's decisions.
    const sync = await authFetch(`/api/v1/documents/${state.currentJobId}/detections`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ entities: state.entities })
    });
    if (!sync.ok) throw new Error(await errorMessage(sync, "No se pudieron guardar los cambios de la revisión."));

    // 2. Anonymize
    const selectedStrategy = document.querySelector('input[name="strategy"]:checked').value;
    const placeholder = customPlaceholder.value.trim() || null;

    const res = await authFetch(`/api/v1/documents/${state.currentJobId}/anonymize`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        strategy: selectedStrategy,
        custom_placeholder: placeholder
      })
    });

    if (!res.ok) {
      throw new Error(await errorMessage(res, "No se pudo anonimizar el documento."));
    }

    setStep("anonymize", "completed");
    renderResultView(await res.json());
  } catch (error) {
    setStep("anonymize", "error");
    setStep("review", "processing");
    showMessage(reviewError, error.message);
  } finally {
    stopElapsedTimer();
    reviewProgress.hidden = true;
    setBusy(false);
    btnExecuteAnonymization.textContent = "🛡️ Anonimizar Documento";
  }
});

// Render Result View
function renderResultView(data) {
  const partial = !!data.analysis_partial;
  const visualApplied = !!data.visual_redaction_applied;
  const visualPages = Array.isArray(data.visually_redacted_pages) ? data.visually_redacted_pages : [];
  const vdet = data.verification_details || {};

  resStrategy.textContent = data.strategy_used;
  resMode.textContent = visualApplied
    ? `Redacción visual irreversible en píxeles (${visualPages.length} pág.: ${formatPageList(visualPages)})`
    : "Redacción digital nativa";
  resCount.textContent = `${data.total_anonymized} elementos anonimizados`;
  if (data.stats && data.stats.verification_passed) {
    resVerification.textContent = visualApplied
      ? `Superada (píxeles + OCR independiente en ${vdet.pages_verified || visualPages.length} pág. / ${vdet.regions_pixel_verified || 0} regiones)`
      : "Superada (sin texto residual ni metadatos)";
  } else {
    resVerification.textContent = "No disponible";
  }
  btnDownload.dataset.url = data.download_url;
  showMessage(resError, "");

  resPartial.hidden = !partial;
  resIcon.textContent = partial ? "!" : "✓";
  resIcon.classList.toggle("partial", partial);
  resTitle.textContent = partial
    ? "Documento generado con análisis parcial"
    : (visualApplied ? "Documento anonimizado visualmente" : "Documento anonimizado");
  resLead.textContent = visualApplied
    ? "Las regiones sensibles fueron sobrescritas en los píxeles, el PDF fue reconstruido sin imágenes ni capas originales y la verificación OCR posterior no recuperó los datos protegidos."
    : "La verificación automática no encontró texto residual de las entidades seleccionadas. Revise el documento antes de utilizarlo o distribuirlo.";
  btnDownload.textContent = partial
    ? "📥 Descargar (resultado no definitivo)"
    : "📥 Descargar documento anonimizado";

  resWarnings.replaceChildren();
  const warnings = data.warnings || [];
  if (warnings.length > 0) {
    resWarnings.appendChild(el("strong", "", "Observaciones de seguridad:"));
    const ul = document.createElement("ul");
    warnings.forEach(w => ul.appendChild(el("li", "", w)));
    resWarnings.appendChild(ul);
  }
  resWarnings.hidden = warnings.length === 0;

  setStep("download", "pending");
  reviewSection.classList.remove("active");
  resultSection.classList.add("active");
}

btnDownload.addEventListener("click", async () => {
  if (state.busy) return;
  setBusy(true);
  showMessage(resError, "");
  setStep("download", "processing");
  try {
    const res = await authFetch(btnDownload.dataset.url);
    if (!res.ok) throw new Error(await errorMessage(res, "No se pudo descargar el documento."));
    const blob = await res.blob();
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = `anonimizado_${state.currentJobId.slice(0, 8)}.${state.currentFormat}`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(link.href), 10000);
    setStep("download", "completed");
  } catch (error) {
    setStep("download", "error");
    showMessage(resError, error.message);
  } finally {
    setBusy(false);
  }
});

function resetToUpload() {
  if (state.busy) return;
  stopElapsedTimer();
  discardServerJob();
  state.currentFilename = "";
  state.currentFormat = "";
  state.entities = [];
  state.partial = false;
  state.activeEngines = [];
  state.degradedEngines = [];
  state.visualRedactionBlocked = false;
  state.ocrSummary = null;
  state.selectedFile = null;
  fileInput.value = "";
  fileCard.hidden = true;
  uploadProgress.hidden = true;
  progressHint.hidden = true;
  recoveryBox.hidden = true;
  reviewProgress.hidden = true;
  ollamaDegradedBanner.hidden = true;
  visualRedactionBanner.hidden = true;
  visualReadyBanner.hidden = true;
  ocrSummaryPanel.hidden = true;
  btnExecuteAnonymization.disabled = false;
  dropZone.hidden = false;
  showMessage(uploadError, "");
  showMessage(reviewError, "");
  resetPipeline();

  reviewSection.classList.remove("active");
  resultSection.classList.remove("active");
  uploadSection.classList.add("active");
}

loadLimits();
