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
  activeConfidenceFilter: "ALL",
  activeStatusFilter: "ALL",
  searchQuery: "",
  activeEntityId: null,
  editingEntityId: null,
  groupActiveIndex: {},
  expandedGroups: {},
  reviewedIds: new Set()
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
    confidenceFilter,
    statusFilter,
    variableSearchInput,
    btnToggleManualForm
  ].forEach(ctrl => {
    if (ctrl) ctrl.disabled = flag;
  });
  entitiesTableBody.querySelectorAll(".entity-chk, [data-delete-id], [data-action]").forEach(ctrl => {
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
const landingSection = document.getElementById("landingSection");
const appWorkspace = document.getElementById("appWorkspace");
const landingNav = document.getElementById("landingNav");
const brandHomeLink = document.getElementById("brandHomeLink");
const btnHeaderGoLanding = document.getElementById("btnHeaderGoLanding");
const btnOpenApp = document.getElementById("btnOpenApp");
const btnHeroStart = document.getElementById("btnHeroStart");
const btnFooterStart = document.getElementById("btnFooterStart");
const footerOpenAppLink = document.getElementById("footerOpenAppLink");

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
const statusFilter = document.getElementById("statusFilter");
const variableSearchInput = document.getElementById("variableSearchInput");
const selectionCountLabel = document.getElementById("selectionCountLabel");
const reviewProgressPill = document.getElementById("reviewProgressPill");
const partialRepeatBanner = document.getElementById("partialRepeatBanner");
const partialRepeatMessage = document.getElementById("partialRepeatMessage");
const btnToggleManualForm = document.getElementById("btnToggleManualForm");
const btnCancelManual = document.getElementById("btnCancelManual");
const manualAddPanel = document.getElementById("manualAddPanel");
const strategySummaryLabel = document.getElementById("strategySummaryLabel");
const reviewWorkspace = document.getElementById("reviewWorkspace");
const panelSplitter = document.getElementById("panelSplitter");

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

function updateHeaderAppCtaLabel() {
  if (!btnOpenApp) return;
  if (reviewSection && reviewSection.classList.contains("active") && state.currentJobId) {
    btnOpenApp.textContent = "Volver a tu revisión";
  } else if (resultSection && resultSection.classList.contains("active") && state.currentJobId) {
    btnOpenApp.textContent = "Volver al resultado";
  } else {
    btnOpenApp.textContent = "Abrir aplicación";
  }
}

function enterApp(updateHash = true) {
  if (landingSection) landingSection.hidden = true;
  if (appWorkspace) appWorkspace.hidden = false;
  if (landingNav) landingNav.hidden = true;
  if (btnHeaderGoLanding) btnHeaderGoLanding.hidden = false;
  if (btnOpenApp) btnOpenApp.hidden = true;

  if (updateHash && typeof window !== "undefined" && window.history && typeof window.history.replaceState === "function") {
    if (window.location.hash !== "#app") {
      window.history.replaceState(null, "", "#app");
    }
  }
  if (typeof window !== "undefined" && typeof window.scrollTo === "function") {
    window.scrollTo({ top: 0, behavior: "auto" });
  }
  // If returning to an active PDF review, refresh fit-to-width layout after pane becomes visible
  if (reviewSection && reviewSection.classList.contains("active") && state.currentFormat === "pdf") {
    const pv = getPdfViewer();
    if (pv && pv.pdfDoc && pv.zoomMode === "fit") {
      setTimeout(() => pv.rerenderAll(), 30);
    }
  }
}

function showLanding(anchorId, updateHash = true) {
  if (!landingSection || !appWorkspace) return;
  landingSection.hidden = false;
  appWorkspace.hidden = true;
  if (landingNav) landingNav.hidden = false;
  if (btnHeaderGoLanding) btnHeaderGoLanding.hidden = true;
  if (btnOpenApp) btnOpenApp.hidden = false;
  updateHeaderAppCtaLabel();

  const targetHash = anchorId ? `#${anchorId}` : "#inicio";
  if (updateHash && typeof window !== "undefined" && window.history && typeof window.history.replaceState === "function") {
    window.history.replaceState(null, "", targetHash);
  }
  if (anchorId && anchorId !== "inicio") {
    const targetEl = document.getElementById(anchorId);
    if (targetEl && typeof targetEl.scrollIntoView === "function") {
      const reduced =
        typeof window !== "undefined" &&
        typeof window.matchMedia === "function" &&
        window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      targetEl.scrollIntoView({ behavior: reduced ? "auto" : "smooth", block: "start" });
      return;
    }
  }
  if (typeof window !== "undefined" && typeof window.scrollTo === "function") {
    window.scrollTo({ top: 0, behavior: "auto" });
  }
}

function initLandingNavigation() {
  if (btnOpenApp) btnOpenApp.addEventListener("click", () => enterApp(true));
  if (btnHeroStart) btnHeroStart.addEventListener("click", () => enterApp(true));
  if (btnFooterStart) btnFooterStart.addEventListener("click", () => enterApp(true));
  if (footerOpenAppLink) {
    footerOpenAppLink.addEventListener("click", (ev) => {
      ev.preventDefault();
      enterApp(true);
    });
  }
  if (btnHeaderGoLanding) {
    btnHeaderGoLanding.addEventListener("click", () => showLanding("inicio", true));
  }
  if (brandHomeLink) {
    brandHomeLink.addEventListener("click", (ev) => {
      ev.preventDefault();
      showLanding("inicio", true);
    });
  }
  if (typeof document.querySelectorAll === "function") {
    document.querySelectorAll("[data-landing-anchor]").forEach((link) => {
      link.addEventListener("click", (ev) => {
        ev.preventDefault();
        showLanding(link.dataset.landingAnchor, true);
      });
    });
  }
  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("hashchange", () => {
      const h = (window.location.hash || "").replace(/^#/, "");
      if (h === "app") {
        enterApp(false);
      } else {
        showLanding(h || "inicio", false);
      }
    });
  }
}
initLandingNavigation();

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
    enterApp(false);
    state.currentJobId = pending.jobId;
    state.accessToken = pending.accessToken;
    state.currentFilename = pending.filename || "Documento";
    state.currentFormat = pending.format || "pdf";
    recoverExistingAnalysis(true);
    return;
  }

  if (typeof window !== "undefined" && window.location && window.location.hash === "#app") {
    enterApp(false);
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

function uiConfirm(options) {
  const ui = typeof globalThis !== "undefined" ? globalThis.AnonDocUI : null;
  if (ui && typeof ui.confirmAction === "function") {
    return ui.confirmAction(options);
  }
  const msg = typeof options === "string" ? options : (options && options.message) || "¿Continuar?";
  return Promise.resolve(typeof confirm === "function" ? Boolean(confirm(msg)) : true);
}

function uiToast(message, variant) {
  const ui = typeof globalThis !== "undefined" ? globalThis.AnonDocUI : null;
  if (ui && typeof ui.showToast === "function") {
    ui.showToast(message, variant);
  }
}

async function reanalyze() {
  if (state.busy || !state.currentJobId) return;
  const ok = await uiConfirm({
    title: "Reintentar análisis",
    message: "Se repetirá el análisis del documento y se perderán las ediciones realizadas en esta lista. ¿Desea continuar?",
    confirmLabel: "Reintentar análisis",
    cancelLabel: "Cancelar",
  });
  if (!ok) return;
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

function getReviewState() {
  return typeof globalThis !== "undefined" ? globalThis.AnonDocReviewState || null : null;
}

function getPdfViewer() {
  return typeof globalThis !== "undefined" ? globalThis.AnonDocPdfViewer || null : null;
}

function getDocxViewer() {
  return typeof globalThis !== "undefined" ? globalThis.AnonDocDocxViewer || null : null;
}

function getVisibleEntitiesList() {
  const rs = getReviewState();
  return rs ? rs.getVisibleEntities(state.entities) : state.entities;
}

function syncViewerContext() {
  if (state.currentFormat === "docx") {
    const docxViewer = getDocxViewer();
    if (docxViewer && typeof docxViewer.setReviewContext === "function") {
      docxViewer.setReviewContext(state.entities, state.activeEntityId);
    }
    return;
  }
  const viewer = getPdfViewer();
  if (viewer && typeof viewer.setReviewContext === "function") {
    viewer.setReviewContext(state.entities, state.ocrSummary, state.activeEntityId);
  }
}

function scrollVariableCardIntoView(entityId) {
  if (!entitiesTableBody || typeof entitiesTableBody.querySelector !== "function") return;
  const cards = entitiesTableBody.querySelectorAll ? entitiesTableBody.querySelectorAll("[data-entity-ids]") : [];
  for (let i = 0; i < cards.length; i++) {
    const ids = (cards[i].dataset.entityIds || "").split(",");
    if (ids.includes(entityId)) {
      if (typeof cards[i].scrollIntoView === "function") {
        const reduced =
          typeof window !== "undefined" &&
          typeof window.matchMedia === "function" &&
          window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        cards[i].scrollIntoView({ behavior: reduced ? "auto" : "smooth", block: "nearest" });
      }
      break;
    }
  }
}

function handleViewerHighlightSelected(entityId) {
  const ent = state.entities.find(e => e.id === entityId);
  if (!ent) return;
  state.activeEntityId = entityId;
  state.reviewedIds.add(entityId);

  // Sync group stepper index so the exact clicked occurrence is active in the right panel
  const rs = getReviewState();
  if (rs) {
    const key = ent.category + "::" + rs.normalizeText(ent.original_text);
    const sameGroup = getVisibleEntitiesList().filter(
      item => item.category === ent.category && rs.normalizeText(item.original_text) === rs.normalizeText(ent.original_text)
    );
    const idx = sameGroup.findIndex(item => item.id === entityId);
    if (idx >= 0) state.groupActiveIndex[key] = idx;
  }

  // If current filters hide this entity, reset filters so user can see the clicked variable immediately
  const visibleGroups = rs
    ? rs.buildVisualGroups(state.entities, {
        search: state.searchQuery,
        category: state.activeCategoryFilter,
        confidence: state.activeConfidenceFilter,
        status: state.activeStatusFilter,
      })
    : [];
  const isShown = visibleGroups.some(g => g.items.some(i => i.id === entityId));
  if (rs && !isShown) {
    state.activeCategoryFilter = "ALL";
    state.activeConfidenceFilter = "ALL";
    state.activeStatusFilter = "ALL";
    state.searchQuery = "";
    categoryFilter.value = "ALL";
    confidenceFilter.value = "ALL";
    if (statusFilter) statusFilter.value = "ALL";
    if (variableSearchInput) variableSearchInput.value = "";
  }

  updateMetrics();
  renderEntitiesTable();
  scrollVariableCardIntoView(entityId);
}

async function initDocumentViewerForReview() {
  if (state.currentFormat === "docx") {
    const pdfViewer = getPdfViewer();
    if (pdfViewer && typeof pdfViewer.destroy === "function") {
      await pdfViewer.destroy();
    }
    const docxViewer = getDocxViewer();
    if (!docxViewer) {
      if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
        document.addEventListener("anondoc:docxviewer-ready", () => {
          if (reviewSection && reviewSection.classList.contains("active") && state.currentFormat === "docx") {
            initDocumentViewerForReview();
          }
        }, { once: true });
      }
      return;
    }
    docxViewer.onHighlightClick = handleViewerHighlightSelected;
    if (pdfViewer) {
      pdfViewer.onLocalFileReattach = async (reattachedFile) => {
        if (state.currentFormat !== "docx") return;
        state.selectedFile = reattachedFile;
        await docxViewer.loadFile(reattachedFile);
        docxViewer.setReviewContext(state.entities, state.activeEntityId);
        uiToast("Vista estructurada local vinculada (sin enviar al servidor).", "success");
      };
    }
    const loaded = await docxViewer.loadFile(state.selectedFile);
    if (loaded) {
      docxViewer.setReviewContext(state.entities, state.activeEntityId);
      const firstVisible = getVisibleEntitiesList()[0];
      if (firstVisible) {
        state.activeEntityId = firstVisible.id;
        docxViewer.setActiveEntityId(firstVisible.id);
      }
    }
    return;
  }

  const docxViewer = getDocxViewer();
  if (docxViewer && typeof docxViewer.destroy === "function") {
    docxViewer.destroy();
  }
  const viewer = getPdfViewer();
  if (!viewer) {
    if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
      document.addEventListener("anondoc:pdfviewer-ready", () => {
        if (reviewSection && reviewSection.classList.contains("active") && state.currentFormat === "pdf") {
          initDocumentViewerForReview();
        }
      }, { once: true });
    }
    return;
  }
  viewer.onHighlightClick = handleViewerHighlightSelected;
  viewer.onLocalFileReattach = async (reattachedFile) => {
    state.selectedFile = reattachedFile;
    if (state.currentFormat === "docx") {
      const dv = getDocxViewer();
      if (dv) {
        await dv.loadFile(reattachedFile);
        dv.setReviewContext(state.entities, state.activeEntityId);
      }
    } else {
      viewer.setReviewContext(state.entities, state.ocrSummary, state.activeEntityId);
    }
    uiToast("Vista previa local vinculada (sin enviar al servidor).", "success");
  };

  if (state.currentFormat === "pdf") {
    const reattachInput = document.getElementById("pdfReattachInput");
    if (reattachInput) reattachInput.accept = ".pdf";
    const loaded = await viewer.loadFile(state.selectedFile);
    if (loaded) {
      viewer.setReviewContext(state.entities, state.ocrSummary, state.activeEntityId);
      const firstVisible = getVisibleEntitiesList()[0];
      if (firstVisible) {
        state.activeEntityId = firstVisible.id;
        viewer.setActiveEntityId(firstVisible.id);
      }
    }
  }
}

function renderReviewView(data) {
  clearPendingJob();
  const rs = getReviewState();
  state.entities = rs ? rs.hydrateEntities(data.entities || []) : (data.entities || []);
  state.categories = data.categories_found || [];
  state.partial = !!data.analysis_partial;
  state.activeEngines = Array.isArray(data.active_engines) ? data.active_engines : [];
  state.degradedEngines = Array.isArray(data.degraded_engines) ? data.degraded_engines : [];
  state.activeCategoryFilter = "ALL";
  state.activeConfidenceFilter = "ALL";
  state.activeStatusFilter = "ALL";
  state.searchQuery = "";
  state.activeEntityId = null;
  state.editingEntityId = null;
  state.groupActiveIndex = {};
  state.expandedGroups = {};
  state.reviewedIds = new Set();

  confidenceFilter.value = "ALL";
  if (statusFilter) statusFilter.value = "ALL";
  if (variableSearchInput) variableSearchInput.value = "";
  if (manualAddPanel) manualAddPanel.hidden = true;

  docTitle.textContent = state.currentFilename;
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

  // Populate Categories Filter using safe DOM nodes
  const allCatOpt = document.createElement("option");
  allCatOpt.value = "ALL";
  allCatOpt.textContent = "Todas las categorías";
  categoryFilter.replaceChildren(allCatOpt);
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
  enterApp(true);
  uploadSection.classList.remove("active");
  resultSection.classList.remove("active");
  reviewSection.classList.add("active");
  updateHeaderAppCtaLabel();

  initDocumentViewerForReview();
}

function updatePartialRepeatBanner() {
  if (!partialRepeatBanner || !partialRepeatMessage) return;
  const rs = getReviewState();
  const warnings = rs ? rs.computePartialRepeatWarnings(state.entities) : [];
  if (warnings.length === 0) {
    partialRepeatBanner.hidden = true;
    partialRepeatMessage.textContent = "";
    return;
  }
  const sample = warnings.slice(0, 3).map(w => `«${w.text}»`).join(", ");
  const extra = warnings.length > 3 ? ` y ${warnings.length - 3} más` : "";
  partialRepeatMessage.textContent =
    `El motor actual busca y anonimiza cada valor seleccionado en todo el documento. ` +
    `${sample}${extra} tiene apariciones excluidas o editadas individualmente mientras otras idénticas siguen seleccionadas; ` +
    `para no anonimizar el valor original, excluye o edita todas sus apariciones.`;
  partialRepeatBanner.hidden = false;
}

function updateMetrics() {
  const visible = getVisibleEntitiesList();
  const selectedCount = visible.filter(e => e.selected).length;
  const reviewedCount = visible.filter(e => state.reviewedIds.has(e.id)).length;

  chipTotal.textContent = visible.length;
  chipHigh.textContent = visible.filter(e => e.confidence === "HIGH").length;
  chipMed.textContent = visible.filter(e => e.confidence === "MEDIUM").length;
  chipLow.textContent = visible.filter(e => e.confidence === "LOW").length;

  docMeta.textContent =
    `${state.currentFormat.toUpperCase()} · ${visible.length} detecciones · ${selectedCount} se anonimizarán`;
  if (selectionCountLabel) {
    selectionCountLabel.textContent = `${selectedCount} de ${visible.length} seleccionadas`;
  }
  if (reviewProgressPill) {
    reviewProgressPill.textContent = `${reviewedCount} / ${visible.length} revisadas`;
  }
  if (!state.busy && btnExecuteAnonymization) {
    btnExecuteAnonymization.textContent =
      selectedCount > 0 ? `Anonimizar documento (${selectedCount})` : "Anonimizar documento";
  }

  const counts = {};
  visible.forEach(e => { counts[e.category] = (counts[e.category] || 0) + 1; });
  categorySummary.replaceChildren(...Object.keys(counts).sort().map(cat => {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "chip chip-total category-chip-btn" + (state.activeCategoryFilter === cat ? " is-active" : "");
    chip.dataset.filterCat = cat;
    chip.textContent = `${CATEGORY_LABELS[cat] || cat}: `;
    const n = document.createElement("strong");
    n.textContent = counts[cat];
    chip.appendChild(n);
    return chip;
  }));

  updatePartialRepeatBanner();
  syncViewerContext();
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function syncMasterCheckbox() {
  const visible = getVisibleEntitiesList();
  const total = visible.length;
  const selected = visible.filter(e => e.selected).length;
  masterCheckbox.checked = total > 0 && selected === total;
  masterCheckbox.indeterminate = selected > 0 && selected < total;
}

function formatLocationBadge(entity) {
  const raw = String(entity.page_or_section || "").trim();
  if (/^\d+$/.test(raw)) return `Pág. ${raw}`;
  return raw || "Manual";
}

function buildInlineEditor(group, activeEntity) {
  const rs = getReviewState();
  const canEdit = rs ? rs.canEditEntityText(activeEntity, state.ocrSummary) : { allowed: true, reason: "" };
  const sameTextCount = rs ? rs.findSameTextEntities(state.entities, activeEntity).length : 1;

  const editor = el("div", "var-editor");
  editor.dataset.editorFor = activeEntity.id;

  const textWrap = el("div", "");
  const textLabel = el("label", "", "Texto a anonimizar");
  const textInput = document.createElement("input");
  textInput.type = "text";
  textInput.className = "text-input";
  textInput.value = activeEntity.original_text;
  textInput.maxLength = 500;
  textInput.dataset.editorField = "text";
  if (!canEdit.allowed) {
    textInput.disabled = true;
    textInput.title = canEdit.reason;
  }
  textWrap.append(textLabel, textInput);
  editor.appendChild(textWrap);

  if (!canEdit.allowed) {
    editor.appendChild(el("div", "var-inline-notice is-info", canEdit.reason));
  }

  const catWrap = el("div", "");
  const catLabel = el("label", "", "Categoría");
  const catSelect = document.createElement("select");
  catSelect.className = "select-input select-block";
  catSelect.dataset.editorField = "category";
  Object.keys(CATEGORY_LABELS).forEach(catKey => {
    const opt = document.createElement("option");
    opt.value = catKey;
    opt.textContent = CATEGORY_LABELS[catKey];
    if (catKey === activeEntity.category) opt.selected = true;
    catSelect.appendChild(opt);
  });
  catWrap.append(catLabel, catSelect);
  editor.appendChild(catWrap);

  if (sameTextCount > 1 && canEdit.allowed) {
    const scopeBox = el("div", "var-editor-scope");
    scopeBox.appendChild(el("strong", "", `Este texto aparece ${sameTextCount} veces:`));

    const optAll = document.createElement("label");
    const rAll = document.createElement("input");
    rAll.type = "radio";
    rAll.name = "editScope_" + activeEntity.id;
    rAll.value = "all";
    rAll.checked = true;
    optAll.append(rAll, document.createTextNode(`Modificar todas las apariciones (${sameTextCount}) — recomendado`));

    const optOne = document.createElement("label");
    const rOne = document.createElement("input");
    rOne.type = "radio";
    rOne.name = "editScope_" + activeEntity.id;
    rOne.value = "single";
    optOne.append(rOne, document.createTextNode("Solo esta aparición (las demás mantendrán el texto original activo)"));

    scopeBox.append(optAll, optOne);
    editor.appendChild(scopeBox);
  }

  const actions = el("div", "var-editor-actions");
  const btnCancel = el("button", "btn btn-ghost btn-xs", "Cancelar");
  btnCancel.type = "button";
  btnCancel.dataset.action = "cancel-edit";

  const btnSave = el("button", "btn btn-primary btn-xs", "Guardar cambios");
  btnSave.type = "button";
  btnSave.dataset.action = "save-edit";
  btnSave.dataset.entityId = activeEntity.id;

  actions.append(btnCancel, btnSave);
  editor.appendChild(actions);
  return editor;
}

function buildGroupCard(group) {
  const count = group.items.length;
  const rawIdx = Number(state.groupActiveIndex[group.key] || 0);
  const activeIdx = Math.max(0, Math.min(count - 1, rawIdx));
  const activeEnt = group.items[activeIdx];
  const isActive = group.items.some(item => item.id === state.activeEntityId);
  const allExcluded = group.selectedCount === 0;
  const isEditing = group.items.some(item => item.id === state.editingEntityId);
  const isExpanded = Boolean(state.expandedGroups[group.key]);

  const card = el("div", "var-card");
  card.setAttribute("role", "listitem");
  card.dataset.groupKey = group.key;
  card.dataset.entityIds = group.items.map(i => i.id).join(",");
  if (isActive) card.classList.add("is-active");
  if (allExcluded) card.classList.add("is-excluded");

  // Top row: checkbox + clickable main info + occurrence stepper
  const top = el("div", "var-card-top");

  const chk = document.createElement("input");
  chk.type = "checkbox";
  chk.className = "entity-chk";
  chk.dataset.id = activeEnt.id;
  chk.dataset.groupKey = group.key;
  chk.checked = group.selectedCount === count;
  chk.indeterminate = group.selectedCount > 0 && group.selectedCount < count;
  chk.disabled = state.busy;
  chk.setAttribute("aria-label", `Incluir ${group.displayText} en la anonimización`);
  top.appendChild(chk);

  const main = el("div", "var-card-main");
  main.dataset.action = "focus";
  main.dataset.entityId = activeEnt.id;
  main.dataset.groupKey = group.key;

  const valRow = el("div", "var-value-row");
  valRow.appendChild(el("span", "var-text", group.displayText));
  main.appendChild(valRow);

  const badges = el("div", "var-badges-row");
  badges.appendChild(el("span", "badge-page", formatLocationBadge(activeEnt)));
  if (count > 1) {
    badges.appendChild(el("span", "badge-category", `${count} apariciones`));
  }
  if (activeEnt._isReplacement) {
    badges.appendChild(el("span", "badge-edited", "Editada"));
  } else if (activeEnt.is_manual) {
    badges.appendChild(el("span", "badge-manual", "Manual"));
  }
  if (allExcluded) {
    badges.appendChild(el("span", "badge-excluded", "Excluida"));
  }
  if (!activeEnt.is_manual && activeEnt.content_origin === "ocr") {
    const pct = typeof activeEnt.ocr_confidence === "number" ? ` ${Math.round(activeEnt.ocr_confidence * 100)}%` : "";
    badges.appendChild(el("span", activeEnt.requires_manual_review ? "badge-ocr badge-ocr-warn" : "badge-ocr", `OCR${pct}`));
  }
  if (!activeEnt.is_manual) {
    badges.appendChild(el(
      "span",
      `badge-confidence ${CONFIDENCE_LABELS[activeEnt.confidence] ? activeEnt.confidence : ""}`,
      CONFIDENCE_LABELS[activeEnt.confidence] || activeEnt.confidence
    ));
  }
  if (group.needsReview) {
    badges.appendChild(el("span", "badge-review", "Revisar"));
  }
  if (state.reviewedIds.has(activeEnt.id)) {
    badges.appendChild(el("span", "badge-reviewed", "Revisada"));
  }
  main.appendChild(badges);

  if (activeEnt.context) {
    const ctx = el("div", "var-context", activeEnt.context);
    ctx.title = activeEnt.context;
    main.appendChild(ctx);
  }
  top.appendChild(main);

  // Repeated occurrence stepper ◀ 1/N ▶
  if (count > 1) {
    const nav = el("div", "var-occ-nav");
    const prevBtn = el("button", "var-occ-btn", "‹");
    prevBtn.type = "button";
    prevBtn.title = "Aparición anterior";
    prevBtn.setAttribute("aria-label", "Aparición anterior");
    prevBtn.dataset.action = "step-occ";
    prevBtn.dataset.groupKey = group.key;
    prevBtn.dataset.delta = "-1";

    const counter = el("span", "", `${activeIdx + 1}/${count}`);

    const nextBtn = el("button", "var-occ-btn", "›");
    nextBtn.type = "button";
    nextBtn.title = "Siguiente aparición";
    nextBtn.setAttribute("aria-label", "Siguiente aparición");
    nextBtn.dataset.action = "step-occ";
    nextBtn.dataset.groupKey = group.key;
    nextBtn.dataset.delta = "1";

    nav.append(prevBtn, counter, nextBtn);
    top.appendChild(nav);
  }

  card.appendChild(top);

  // Partial-selection warning for repeated identical strings
  if (group.partialRepeatWarning) {
    const warnText =
      `Atención: ${group.partialRepeatWarning.selectedCount} de ${group.partialRepeatWarning.total} apariciones idénticas ` +
      "siguen seleccionadas. El motor anonimizará todas las apariciones de este texto mientras al menos una siga activa.";
    card.appendChild(el("div", "var-inline-notice is-warning", warnText));
  }

  // Client-side approximate visual search notice for manual entries (PDF digital or DOCX)
  if (activeEnt.is_manual && activeEnt._clientSearchStatus) {
    const docLabel = state.currentFormat === "docx" ? "la vista estructurada del DOCX" : "el texto digital del PDF";
    if (activeEnt._clientSearchStatus === "not_found") {
      card.appendChild(el(
        "div",
        "var-inline-notice is-info",
        `No se encontró coincidencia visual en ${docLabel}. El motor igualmente intentará buscarlo al anonimizar.`
      ));
    } else if (activeEnt._clientSearchStatus === "scanned_blocked") {
      card.appendChild(el(
        "div",
        "var-inline-notice is-warning",
        "Las páginas escaneadas requieren coordenadas OCR del motor; esta entrada manual solo aplicará a páginas con texto digital."
      ));
    } else if (Array.isArray(activeEnt._clientMatches) && activeEnt._clientMatches.length > 0) {
      const mList = activeEnt._clientMatches;
      const mIdx = Math.max(0, Math.min(mList.length - 1, activeEnt._activeClientMatchIdx || 0));
      const mNotice = el("div", "var-inline-notice is-info");
      const locStr = state.currentFormat === "docx"
        ? String(mList[mIdx].label || mList[mIdx].page)
        : `Pág. ${mList[mIdx].page}`;
      mNotice.appendChild(el(
        "div",
        "",
        mList.length > 1
          ? `Localización visual aproximada en ${docLabel} (no certificada por el motor): ${mList.length} coincidencias encontradas (mostrando ${mIdx + 1}/${mList.length}, ${locStr}).`
          : `Localización visual aproximada en ${docLabel} (no certificada por el motor): ${locStr}.`
      ));
      if (mList.length > 1) {
        const bar = el("div", "var-manual-match-bar");
        const prevM = el("button", "btn btn-outline btn-xs", "‹ Anterior");
        prevM.type = "button";
        prevM.dataset.action = "step-client-match";
        prevM.dataset.entityId = activeEnt.id;
        prevM.dataset.delta = "-1";

        const nextM = el("button", "btn btn-outline btn-xs", "Siguiente ›");
        nextM.type = "button";
        nextM.dataset.action = "step-client-match";
        nextM.dataset.entityId = activeEnt.id;
        nextM.dataset.delta = "1";

        bar.append(prevM, nextM);
        mNotice.appendChild(bar);
      }
      card.appendChild(mNotice);
    }
  } else if (!activeEnt.is_manual && activeEnt._docxUnlocated) {
    card.appendChild(el(
      "div",
      "var-inline-notice is-info",
      "Esta detección no pudo ubicarse visualmente en la vista estructurada del DOCX, pero sigue activa y editable desde este panel."
    ));
  }

  // Contextual actions row
  const actRow = el("div", "var-card-actions");

  const btnLoc = el("button", "btn btn-ghost btn-xs", "Localizar");
  btnLoc.type = "button";
  btnLoc.dataset.action = "focus";
  btnLoc.dataset.entityId = activeEnt.id;
  btnLoc.dataset.groupKey = group.key;
  actRow.appendChild(btnLoc);

  const btnEdit = el("button", "btn btn-ghost btn-xs", "Editar");
  btnEdit.type = "button";
  btnEdit.dataset.action = "start-edit";
  btnEdit.dataset.entityId = activeEnt.id;
  actRow.appendChild(btnEdit);

  const btnToggleSel = el("button", "btn btn-ghost btn-xs", allExcluded ? "Restaurar" : "Excluir");
  btnToggleSel.type = "button";
  btnToggleSel.dataset.action = allExcluded ? "restore-group" : "exclude-group";
  btnToggleSel.dataset.groupKey = group.key;
  btnToggleSel.dataset.entityId = activeEnt.id;
  actRow.appendChild(btnToggleSel);

  const isCategoryEdited = !activeEnt.is_manual && activeEnt._origCategory && activeEnt.category !== activeEnt._origCategory;
  if (activeEnt._isReplacement || isCategoryEdited) {
    const btnRevert = el("button", "btn btn-outline btn-xs", "Revertir");
    btnRevert.type = "button";
    btnRevert.dataset.action = "revert-edit";
    btnRevert.dataset.entityId = activeEnt.id;
    actRow.appendChild(btnRevert);
  }

  if (activeEnt.is_manual && activeEnt._userAdded) {
    const btnDel = el("button", "btn btn-ghost btn-xs", "Quitar");
    btnDel.type = "button";
    btnDel.dataset.deleteId = activeEnt.id;
    actRow.appendChild(btnDel);
  }

  if (count > 1) {
    const btnExp = el("button", "btn btn-ghost btn-xs", isExpanded ? "Ocultar lista" : `Ver ${count}`);
    btnExp.type = "button";
    btnExp.dataset.action = "toggle-expand";
    btnExp.dataset.groupKey = group.key;
    actRow.appendChild(btnExp);
  }

  card.appendChild(actRow);

  // Inline Editor when open
  if (isEditing) {
    const editEnt = group.items.find(item => item.id === state.editingEntityId) || activeEnt;
    card.appendChild(buildInlineEditor(group, editEnt));
  }

  // Individual occurrences sub-list (preserves individual backend IDs transparently)
  if (count > 1 && isExpanded) {
    const occList = el("div", "var-occ-list");
    group.items.forEach((occ, idx) => {
      const row = el("div", "var-occ-item" + (occ.id === state.activeEntityId ? " is-active" : ""));
      const left = el("div", "var-occ-item-left");
      const occChk = document.createElement("input");
      occChk.type = "checkbox";
      occChk.className = "entity-chk";
      occChk.dataset.id = occ.id;
      occChk.dataset.individual = "true";
      occChk.checked = Boolean(occ.selected);
      occChk.disabled = state.busy;
      occChk.setAttribute("aria-label", `Aparición ${idx + 1} en ${formatLocationBadge(occ)}`);

      left.append(
        occChk,
        el("span", "badge-page", formatLocationBadge(occ)),
        el("span", "var-occ-snippet", occ.context || `Aparición ${idx + 1}`)
      );

      const goBtn = el("button", "btn btn-ghost btn-xs", "Ver");
      goBtn.type = "button";
      goBtn.dataset.action = "focus-occ";
      goBtn.dataset.entityId = occ.id;
      goBtn.dataset.groupKey = group.key;
      goBtn.dataset.occIndex = String(idx);

      row.append(left, goBtn);
      occList.appendChild(row);
    });
    card.appendChild(occList);
  }

  return card;
}

function renderEntitiesTable() {
  entitiesTableBody.replaceChildren();
  const rs = getReviewState();

  // Fallback for standalone Node.js VM harness where review-state.js is not loaded
  if (!rs) {
    const filtered = state.entities.filter(e => {
      const matchCat = state.activeCategoryFilter === "ALL" || e.category === state.activeCategoryFilter;
      const matchConf = state.activeConfidenceFilter === "ALL" || e.confidence === state.activeConfidenceFilter;
      return matchCat && matchConf;
    });
    filtered.forEach(ent => {
      const row = el("div", "var-card", ent.original_text);
      entitiesTableBody.appendChild(row);
    });
    syncMasterCheckbox();
    return;
  }

  const groups = rs.buildVisualGroups(state.entities, {
    search: state.searchQuery,
    category: state.activeCategoryFilter,
    confidence: state.activeConfidenceFilter,
    status: state.activeStatusFilter,
  });

  if (groups.length === 0) {
    const empty = el("div", "empty-state");
    empty.appendChild(el(
      "p",
      "empty-state-title",
      getVisibleEntitiesList().length === 0
        ? "No se detectaron datos sensibles"
        : "Sin coincidencias con los filtros actuales"
    ));
    empty.appendChild(el(
      "p",
      "empty-state-desc",
      getVisibleEntitiesList().length === 0
        ? "Esto no garantiza que el documento no contenga datos personales: revíselo y agregue detecciones manuales si es necesario."
        : "Prueba limpiando el buscador o cambiando los filtros de categoría, confianza o estado."
    ));
    entitiesTableBody.appendChild(empty);
    syncMasterCheckbox();
    return;
  }

  // Group visually by category section for clear scanning
  const byCategory = new Map();
  groups.forEach(g => {
    if (!byCategory.has(g.category)) byCategory.set(g.category, []);
    byCategory.get(g.category).push(g);
  });

  const frag = document.createDocumentFragment();
  Array.from(byCategory.keys()).sort().forEach(cat => {
    const catGroups = byCategory.get(cat);
    const totalOcc = catGroups.reduce((sum, g) => sum + g.items.length, 0);
    const heading = el("div", "var-cat-heading");
    heading.append(
      el("span", "", CATEGORY_LABELS[cat] || cat),
      el("span", "", String(totalOcc))
    );
    frag.appendChild(heading);
    catGroups.forEach(grp => frag.appendChild(buildGroupCard(grp)));
  });

  entitiesTableBody.appendChild(frag);
  syncMasterCheckbox();
}

async function focusEntityInDocument(entityId) {
  const ent = state.entities.find(e => e.id === entityId);
  if (!ent) return;
  state.activeEntityId = entityId;
  state.reviewedIds.add(entityId);
  updateMetrics();
  renderEntitiesTable();

  if (state.currentFormat === "docx") {
    const docxViewer = getDocxViewer();
    if (docxViewer) {
      const res = docxViewer.focusEntity(ent);
      if (res && !res.located) {
        if (ent.is_manual && !ent._clientSearchStatus) {
          await runClientVisualSearchForManualEntity(ent);
        } else if (!ent.is_manual && docxViewer.model) {
          ent._docxUnlocated = true;
          renderEntitiesTable();
          uiToast("No se pudo localizar visualmente esta detección en la vista DOCX; puedes gestionarla desde el panel.", "info");
        }
      }
    }
    return;
  }

  const viewer = getPdfViewer();
  if (viewer && state.currentFormat === "pdf") {
    const res = await viewer.focusEntity(ent);
    if (res && !res.located && ent.is_manual && !ent._clientSearchStatus) {
      await runClientVisualSearchForManualEntity(ent);
    }
  }
}

async function runClientVisualSearchForManualEntity(entity) {
  if (state.currentFormat === "docx") {
    const docxViewer = getDocxViewer();
    if (!docxViewer || !docxViewer.model) return;
    const found = docxViewer.locateManualTextInDocx(entity.original_text);
    entity._clientSearchStatus = found.status;
    entity._clientMatches = found.matches || [];
    entity._activeClientMatchIdx = 0;
    if (entity._clientMatches.length > 0) {
      entity.page_or_section = String(entity._clientMatches[0].label || "Manual");
      syncViewerContext();
      docxViewer.focusEntity(entity, 0);
    }
    updateMetrics();
    renderEntitiesTable();
    return;
  }

  const viewer = getPdfViewer();
  if (!viewer || state.currentFormat !== "pdf" || !viewer.pdfDoc) return;

  const isFullyScanned =
    state.ocrSummary &&
    Array.isArray(state.ocrSummary.scanned_or_visual_pages) &&
    state.ocrSummary.scanned_or_visual_pages.length > 0 &&
    (!state.ocrSummary.digital_pages || state.ocrSummary.digital_pages.length === 0);

  if (isFullyScanned) {
    entity._clientSearchStatus = "scanned_blocked";
    entity._clientMatches = [];
    renderEntitiesTable();
    return;
  }

  const found = await viewer.locateManualTextOnDigitalPages(entity.original_text, state.ocrSummary);
  entity._clientSearchStatus = found.status;
  entity._clientMatches = found.matches || [];
  entity._activeClientMatchIdx = 0;

  if (entity._clientMatches.length > 0) {
    entity.page_or_section = String(entity._clientMatches[0].page);
    syncViewerContext();
    await viewer.focusEntity(entity);
  }
  updateMetrics();
  renderEntitiesTable();
}

entitiesTableBody.addEventListener("change", (e) => {
  const chk = e.target.closest(".entity-chk");
  if (!chk) return;
  const rs = getReviewState();
  const isIndividual = chk.dataset.individual === "true";
  const ent = state.entities.find(item => item.id === chk.dataset.id);
  if (!ent) return;

  if (rs && !isIndividual && chk.dataset.groupKey) {
    rs.setSelection(state.entities, ent.id, chk.checked, "all");
  } else {
    ent.selected = chk.checked;
  }
  state.reviewedIds.add(ent.id);
  syncMasterCheckbox();
  updateMetrics();
  renderEntitiesTable();
});

// Delegated click actions on variable cards
entitiesTableBody.addEventListener("click", async (ev) => {
  if (state.busy) return;
  if (ev.target.closest(".entity-chk") || ev.target.closest(".var-editor input, .var-editor select")) {
    return;
  }

  const delBtn = ev.target.closest("[data-delete-id]");
  if (delBtn) {
    deleteEntity(delBtn.dataset.deleteId);
    return;
  }

  const actionEl = ev.target.closest("[data-action]");
  if (!actionEl) return;
  const action = actionEl.dataset.action;
  const rs = getReviewState();

  if (action === "focus") {
    await focusEntityInDocument(actionEl.dataset.entityId);
    return;
  }

  if (action === "focus-occ") {
    const gk = actionEl.dataset.groupKey;
    const idx = parseInt(actionEl.dataset.occIndex, 10);
    if (gk && Number.isFinite(idx)) state.groupActiveIndex[gk] = idx;
    await focusEntityInDocument(actionEl.dataset.entityId);
    return;
  }

  if (action === "step-occ" && rs) {
    const gk = actionEl.dataset.groupKey;
    const delta = parseInt(actionEl.dataset.delta, 10) || 1;
    const groups = rs.buildVisualGroups(state.entities, {
      search: state.searchQuery,
      category: state.activeCategoryFilter,
      confidence: state.activeConfidenceFilter,
      status: state.activeStatusFilter,
    });
    const grp = groups.find(g => g.key === gk);
    if (!grp || grp.items.length === 0) return;
    const cur = Number(state.groupActiveIndex[gk] || 0);
    const next = (cur + delta + grp.items.length) % grp.items.length;
    state.groupActiveIndex[gk] = next;
    await focusEntityInDocument(grp.items[next].id);
    return;
  }

  if (action === "step-client-match") {
    const ent = state.entities.find(item => item.id === actionEl.dataset.entityId);
    if (!ent || !Array.isArray(ent._clientMatches) || ent._clientMatches.length === 0) return;
    const delta = parseInt(actionEl.dataset.delta, 10) || 1;
    ent._activeClientMatchIdx = ((ent._activeClientMatchIdx || 0) + delta + ent._clientMatches.length) % ent._clientMatches.length;
    const activeMatch = ent._clientMatches[ent._activeClientMatchIdx];
    ent.page_or_section = String(activeMatch.label || activeMatch.page || "Manual");
    syncViewerContext();
    renderEntitiesTable();
    if (state.currentFormat === "docx") {
      const dv = getDocxViewer();
      if (dv) dv.focusEntity(ent, ent._activeClientMatchIdx);
    } else {
      const viewer = getPdfViewer();
      if (viewer) await viewer.focusEntity(ent);
    }
    return;
  }

  if (action === "toggle-expand") {
    const gk = actionEl.dataset.groupKey;
    state.expandedGroups[gk] = !state.expandedGroups[gk];
    renderEntitiesTable();
    return;
  }

  if (action === "exclude-group" || action === "restore-group") {
    const targetSel = action === "restore-group";
    if (rs) {
      rs.setSelection(state.entities, actionEl.dataset.entityId, targetSel, "all");
    } else {
      const ent = state.entities.find(item => item.id === actionEl.dataset.entityId);
      if (ent) ent.selected = targetSel;
    }
    state.reviewedIds.add(actionEl.dataset.entityId);
    updateMetrics();
    renderEntitiesTable();
    uiToast(targetSel ? "Detección restaurada para anonimización." : "Detección excluida (puedes restaurarla cuando quieras).", "info");
    return;
  }

  if (action === "start-edit") {
    state.editingEntityId = actionEl.dataset.entityId;
    state.activeEntityId = actionEl.dataset.entityId;
    renderEntitiesTable();
    return;
  }

  if (action === "cancel-edit") {
    state.editingEntityId = null;
    renderEntitiesTable();
    return;
  }

  if (action === "save-edit" && rs) {
    const editor = actionEl.closest(".var-editor");
    if (!editor) return;
    const textInput = editor.querySelector('[data-editor-field="text"]');
    const catSelect = editor.querySelector('[data-editor-field="category"]');
    const scopeRadio = editor.querySelector('input[type="radio"]:checked');
    const scope = scopeRadio ? scopeRadio.value : "single";

    const result = rs.applyNonDestructiveEdit(
      state.entities,
      actionEl.dataset.entityId,
      {
        original_text: textInput ? textInput.value : undefined,
        category: catSelect ? catSelect.value : undefined,
      },
      scope,
      state.ocrSummary
    );

    if (!result.ok) {
      showMessage(reviewError, result.error);
      return;
    }
    showMessage(reviewError, "");
    state.editingEntityId = null;
    state.activeEntityId = result.activeId;
    state.reviewedIds.add(result.activeId);

    const editedEnt = state.entities.find(e => e.id === result.activeId);
    if (editedEnt && editedEnt.is_manual && (state.currentFormat === "pdf" || state.currentFormat === "docx")) {
      await runClientVisualSearchForManualEntity(editedEnt);
    } else {
      updateMetrics();
      renderEntitiesTable();
    }
    uiToast("Cambio aplicado (puedes revertirlo en cualquier momento).", "success");
    return;
  }

  if (action === "revert-edit" && rs) {
    const rev = rs.revertEdit(state.entities, actionEl.dataset.entityId);
    if (rev.ok) {
      state.entities = rev.entities;
      state.editingEntityId = null;
      state.activeEntityId = rev.restoredId;
      updateMetrics();
      renderEntitiesTable();
      uiToast("Se restauró la detección original.", "info");
    }
  }
});

function deleteEntity(id) {
  const rs = getReviewState();
  if (rs) {
    const res = rs.removeOrExcludeEntity(state.entities, id);
    state.entities = res.entities;
    if (res.action === "removed") uiToast("Detección manual eliminada.", "info");
    else if (res.action === "reverted") uiToast("Edición revertida a la detección original.", "info");
    else if (res.action === "excluded") uiToast("Detección excluida.", "info");
  } else {
    state.entities = state.entities.filter(e => e.id !== id);
  }
  updateMetrics();
  renderEntitiesTable();
}

btnSelectAll.addEventListener("click", () => {
  getVisibleEntitiesList().forEach(e => { e.selected = true; });
  updateMetrics();
  renderEntitiesTable();
});

btnDeselectAll.addEventListener("click", () => {
  getVisibleEntitiesList().forEach(e => { e.selected = false; });
  updateMetrics();
  renderEntitiesTable();
});

masterCheckbox.addEventListener("change", (e) => {
  const isChecked = e.target.checked;
  getVisibleEntitiesList().forEach(ent => { ent.selected = isChecked; });
  updateMetrics();
  renderEntitiesTable();
});

categoryFilter.addEventListener("change", (e) => {
  state.activeCategoryFilter = e.target.value;
  updateMetrics();
  renderEntitiesTable();
});

confidenceFilter.addEventListener("change", (e) => {
  state.activeConfidenceFilter = e.target.value;
  renderEntitiesTable();
});

if (statusFilter) {
  statusFilter.addEventListener("change", (e) => {
    state.activeStatusFilter = e.target.value;
    renderEntitiesTable();
  });
}

if (variableSearchInput) {
  variableSearchInput.addEventListener("input", (e) => {
    state.searchQuery = e.target.value || "";
    renderEntitiesTable();
  });
}

if (categorySummary) {
  categorySummary.addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-filter-cat]");
    if (!btn || state.busy) return;
    const cat = btn.dataset.filterCat;
    state.activeCategoryFilter = state.activeCategoryFilter === cat ? "ALL" : cat;
    categoryFilter.value = state.activeCategoryFilter;
    updateMetrics();
    renderEntitiesTable();
  });
}

if (btnToggleManualForm && manualAddPanel) {
  btnToggleManualForm.addEventListener("click", () => {
    manualAddPanel.hidden = !manualAddPanel.hidden;
    if (!manualAddPanel.hidden && manualText) manualText.focus();
  });
}

if (btnCancelManual && manualAddPanel) {
  btnCancelManual.addEventListener("click", () => {
    manualAddPanel.hidden = true;
  });
}

// Add Manual Entity
btnAddManual.addEventListener("click", async () => {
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
    is_manual: true,
    content_origin: "native_text",
    bounding_boxes: [],
    _origText: text,
    _origCategory: manualCategory.value,
    _origSelected: true,
    _isReplacement: false,
    _replacesIds: [],
    _replacedById: null,
    _userAdded: true,
    _clientMatches: null,
    _activeClientMatchIdx: 0,
  };

  state.entities.unshift(newEntity);
  state.activeEntityId = newEntity.id;
  state.reviewedIds.add(newEntity.id);
  manualText.value = "";
  if (manualAddPanel) manualAddPanel.hidden = true;
  updateMetrics();
  renderEntitiesTable();
  uiToast("Dato agregado a la lista de anonimización.", "success");

  if (state.currentFormat === "pdf" || state.currentFormat === "docx") {
    await runClientVisualSearchForManualEntity(newEntity);
  }
});

// Keep strategy drawer summary synced with radio choice
if (typeof document.querySelectorAll === "function") {
  document.querySelectorAll('input[name="strategy"]').forEach(radio => {
    radio.addEventListener("change", () => {
      if (strategySummaryLabel && radio.checked) {
        strategySummaryLabel.textContent = STRATEGY_LABELS[radio.value] || radio.value;
      }
    });
  });
}

// Resizable splitter (mouse/touch + keyboard)
function initWorkspaceSplitter() {
  if (!panelSplitter || !reviewWorkspace || typeof window === "undefined") return;
  let currentPct = 58;

  function applyPct(pct) {
    currentPct = Math.max(34, Math.min(74, Math.round(pct)));
    reviewWorkspace.style.setProperty("--left-pane-pct", currentPct + "%");
    panelSplitter.setAttribute("aria-valuenow", String(currentPct));
  }

  panelSplitter.addEventListener("pointerdown", (ev) => {
    ev.preventDefault();
    reviewWorkspace.classList.add("is-resizing");
    const rect = reviewWorkspace.getBoundingClientRect();

    function onMove(moveEv) {
      if (rect.width <= 0) return;
      const pct = ((moveEv.clientX - rect.left) / rect.width) * 100;
      applyPct(pct);
    }

    function onUp() {
      reviewWorkspace.classList.remove("is-resizing");
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
    }

    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
  });

  panelSplitter.addEventListener("keydown", (ev) => {
    if (ev.key === "ArrowLeft") {
      ev.preventDefault();
      applyPct(currentPct - 3);
    } else if (ev.key === "ArrowRight") {
      ev.preventDefault();
      applyPct(currentPct + 3);
    } else if (ev.key === "Home") {
      ev.preventDefault();
      applyPct(34);
    } else if (ev.key === "End") {
      ev.preventDefault();
      applyPct(74);
    }
  });
}
initWorkspaceSplitter();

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
  if (selectedCount === 0) {
    const proceed = await uiConfirm({
      title: "Sin elementos seleccionados",
      message: "No ha seleccionado ninguna detección para anonimizar. ¿Desea generar el documento sin reemplazar datos?",
      confirmLabel: "Generar igualmente",
      cancelLabel: "Volver a revisar",
    });
    if (!proceed) return;
  }

  setBusy(true);
  btnExecuteAnonymization.textContent = "Procesando...";
  reviewProgressText.textContent = "Aplicando anonimización y verificación independiente...";
  reviewProgress.hidden = false;
  startElapsedTimer(reviewProgressElapsed);
  setStep("review", "completed");
  setStep("anonymize", "processing");

  try {
    // 1. Sync the reviewed list using clean API schema (zero private fields, zero duplicate IDs).
    const rs = getReviewState();
    const patchBody = rs ? rs.buildPatchPayload(state.entities) : { entities: state.entities };
    const sync = await authFetch(`/api/v1/documents/${state.currentJobId}/detections`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patchBody)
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
    updateMetrics();
  }
});

const STRATEGY_LABELS = {
  REDACTION: "Redacción",
  PSEUDONYMIZATION: "Seudonimización",
  MASKING: "Enmascaramiento",
};

// Render Result View
function renderResultView(data) {
  const partial = !!data.analysis_partial;
  const visualApplied = !!data.visual_redaction_applied;
  const visualPages = Array.isArray(data.visually_redacted_pages) ? data.visually_redacted_pages : [];
  const vdet = data.verification_details || {};

  resStrategy.textContent = STRATEGY_LABELS[data.strategy_used] || data.strategy_used;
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
    ? "Descargar (resultado no definitivo)"
    : "Descargar documento anonimizado";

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
  enterApp(true);
  reviewSection.classList.remove("active");
  resultSection.classList.add("active");
  updateHeaderAppCtaLabel();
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
    uiToast("Descarga iniciada correctamente.", "success");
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
  state.activeEntityId = null;
  state.editingEntityId = null;
  state.groupActiveIndex = {};
  state.expandedGroups = {};
  state.reviewedIds = new Set();
  state.searchQuery = "";
  state.activeStatusFilter = "ALL";
  const viewer = getPdfViewer();
  if (viewer && typeof viewer.destroy === "function") viewer.destroy();
  const docxViewer = getDocxViewer();
  if (docxViewer && typeof docxViewer.destroy === "function") docxViewer.destroy();
  if (partialRepeatBanner) partialRepeatBanner.hidden = true;
  if (manualAddPanel) manualAddPanel.hidden = true;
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
  updateHeaderAppCtaLabel();
}

loadLimits();
