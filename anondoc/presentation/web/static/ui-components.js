/**
 * AnonDoc - Reusable Accessible UI Components
 * Dialogs, toast notifications, and safe DOM helpers.
 * Zero external dependencies, DOM-only rendering, CSP-safe.
 */
(function (root) {
  "use strict";

  function createEl(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  // ---- Accessible Confirmation Dialog (replaces native confirm()) ----
  let activeConfirmResolver = null;
  let lastFocusedBeforeModal = null;

  function getDialogElements() {
    return {
      backdrop: document.getElementById("confirmDialogBackdrop"),
      dialog: document.getElementById("confirmDialog"),
      title: document.getElementById("confirmDialogTitle"),
      message: document.getElementById("confirmDialogMessage"),
      confirmBtn: document.getElementById("confirmDialogAccept"),
      cancelBtn: document.getElementById("confirmDialogCancel"),
    };
  }

  function closeConfirmDialog(result) {
    const els = getDialogElements();
    if (els.backdrop) {
      els.backdrop.hidden = true;
      els.backdrop.classList.remove("is-open");
    }
    const resolver = activeConfirmResolver;
    activeConfirmResolver = null;
    if (lastFocusedBeforeModal && typeof lastFocusedBeforeModal.focus === "function") {
      try {
        lastFocusedBeforeModal.focus();
      } catch (_) {
        // ignore focus errors
      }
    }
    lastFocusedBeforeModal = null;
    if (resolver) resolver(Boolean(result));
  }

  function initConfirmDialog() {
    const els = getDialogElements();
    if (!els.backdrop || !els.confirmBtn || !els.cancelBtn) return;

    els.confirmBtn.addEventListener("click", function () {
      closeConfirmDialog(true);
    });
    els.cancelBtn.addEventListener("click", function () {
      closeConfirmDialog(false);
    });
    els.backdrop.addEventListener("click", function (ev) {
      if (ev.target === els.backdrop) closeConfirmDialog(false);
    });
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && activeConfirmResolver) {
        ev.preventDefault();
        closeConfirmDialog(false);
      }
    });
  }

  function confirmAction(options) {
    const opts = typeof options === "string" ? { message: options } : (options || {});
    const els = getDialogElements();
    if (!els.backdrop || !els.title || !els.message || !els.confirmBtn || !els.cancelBtn) {
      if (typeof confirm === "function") {
        return Promise.resolve(Boolean(confirm(opts.message || "¿Desea continuar?")));
      }
      return Promise.resolve(true);
    }

    if (activeConfirmResolver) {
      closeConfirmDialog(false);
    }

    lastFocusedBeforeModal = document.activeElement || null;
    els.title.textContent = opts.title || "Confirmar acción";
    els.message.textContent = opts.message || "¿Desea continuar?";
    els.confirmBtn.textContent = opts.confirmLabel || "Continuar";
    els.cancelBtn.textContent = opts.cancelLabel || "Cancelar";

    els.confirmBtn.classList.remove("btn-danger", "btn-primary");
    els.confirmBtn.classList.add(opts.variant === "danger" ? "btn-danger" : "btn-primary");

    els.backdrop.hidden = false;
    els.backdrop.classList.add("is-open");
    if (typeof els.confirmBtn.focus === "function") {
      setTimeout(function () {
        els.confirmBtn.focus();
      }, 10);
    }

    return new Promise(function (resolve) {
      activeConfirmResolver = resolve;
    });
  }

  // ---- Non-intrusive Toast Feedback (max 2 visible, never overlaps primary CTAs) ----
  function showToast(message, variant, durationMs) {
    const region = document.getElementById("toastRegion");
    if (!region || !message) return;

    while (region.children.length >= 2 && region.firstChild) {
      region.removeChild(region.firstChild);
    }

    const kind = variant || "info";
    const ttl = typeof durationMs === "number" ? durationMs : 3200;
    const toast = createEl("div", "toast toast-" + kind);
    toast.setAttribute("role", kind === "danger" ? "alert" : "status");

    const dot = createEl("span", "toast-dot");
    dot.setAttribute("aria-hidden", "true");
    const body = createEl("span", "toast-message", message);

    const dismiss = createEl("button", "toast-close", "×");
    dismiss.type = "button";
    dismiss.setAttribute("aria-label", "Cerrar notificación");

    let timerId = null;
    function removeToast() {
      if (timerId) {
        clearTimeout(timerId);
        timerId = null;
      }
      toast.classList.add("is-leaving");
      setTimeout(function () {
        if (toast.parentNode) toast.parentNode.removeChild(toast);
      }, 160);
    }

    dismiss.addEventListener("click", removeToast);
    toast.append(dot, body, dismiss);
    region.appendChild(toast);

    if (ttl > 0) {
      timerId = setTimeout(removeToast, ttl);
    }
  }

  // ---- Skeleton Builder ----
  function buildSkeletonRows(count) {
    const n = Math.max(1, count || 4);
    const frag = document.createDocumentFragment();
    for (let i = 0; i < n; i++) {
      const item = createEl("div", "skeleton-card");
      item.setAttribute("aria-hidden", "true");
      item.append(
        createEl("div", "skeleton skeleton-line skeleton-w-40"),
        createEl("div", "skeleton skeleton-line skeleton-w-80"),
        createEl("div", "skeleton skeleton-line skeleton-w-60")
      );
      frag.appendChild(item);
    }
    return frag;
  }

  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", initConfirmDialog);
    } else {
      initConfirmDialog();
    }
  }

  root.AnonDocUI = {
    createEl: createEl,
    confirmAction: confirmAction,
    showToast: showToast,
    buildSkeletonRows: buildSkeletonRows,
  };
})(typeof globalThis !== "undefined" ? globalThis : this);
