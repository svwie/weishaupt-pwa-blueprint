/* Admin PIN dialog and Full Telemetry Markdown Export modal. */

import {
  bindDialogLightDismiss,
  getAuthHeaders,
  showToast,
  state,
} from "./state.js?v=37";

export function syncAdminRoleUI() {
  const isAdmin = Boolean(state.isAdmin);
  const roleText = isAdmin ? "Admin" : "Haushalt";
  const btnTitle = isAdmin
    ? "Admin-Berechtigung aktiv"
    : state.allowPin
    ? "Berechtigungsstatus / Admin-PIN"
    : "Haushalt-Modus (PIN nur im LAN verfügbar)";

  const hdrRoleLabel = document.getElementById("hdr-role-label");
  if (hdrRoleLabel) hdrRoleLabel.textContent = roleText;

  const hdrAdminBtn = document.getElementById("btn-admin-badge");
  if (hdrAdminBtn) {
    hdrAdminBtn.classList.toggle("is-admin", isAdmin);
    hdrAdminBtn.title = btnTitle;
    hdrAdminBtn.setAttribute("aria-label", btnTitle);
  }

  const sbRoleLabel = document.getElementById("sb-role-label");
  if (sbRoleLabel) sbRoleLabel.textContent = roleText;

  const sbAdminBtn = document.getElementById("sb-admin-btn");
  if (sbAdminBtn) {
    sbAdminBtn.classList.toggle("is-admin", isAdmin);
    sbAdminBtn.title = btnTitle;
    sbAdminBtn.setAttribute("aria-label", btnTitle);
  }
}

export function handleAdminBadgeClick() {
  if (state.isAdmin) {
    showToast("Admin-Modus bereits aktiv", false);
    return;
  }
  openAdminDialog(null);
}

const _boundConfirmDialogs = new WeakSet();
const _confirmCallbacks = new WeakMap();

/**
 * Open the shared native confirmation modal (`#mode-confirm-dialog`).
 * Fails closed if required DOM elements are missing and executes `onConfirm`
 * only when the dialog closes with `returnValue === "confirm"`.
 */
export function openConfirmDialog(options = {}) {
  const {
    title = "",
    text = "",
    okLabel = "Bestätigen",
    destructive = false,
    onConfirm,
  } = options || {};

  const dialog = document.getElementById("mode-confirm-dialog");
  const titleEl = document.getElementById("modeConfirmTitle");
  const textEl = document.getElementById("modeConfirmText");
  const okBtn = document.getElementById("btn-mode-confirm-ok");
  const cancelBtn = document.getElementById("btn-mode-confirm-cancel");

  if (!dialog || !titleEl || !textEl || !okBtn || !cancelBtn) {
    console.error("openConfirmDialog: missing required #mode-confirm-dialog elements");
    showToast("Bestätigungsdialog nicht verfügbar", true);
    return false;
  }

  if (!_boundConfirmDialogs.has(dialog)) {
    _boundConfirmDialogs.add(dialog);
    bindDialogLightDismiss(dialog, "cancel");
    cancelBtn.addEventListener("click", (event) => {
      event.preventDefault();
      dialog.close("cancel");
    });
    okBtn.addEventListener("click", (event) => {
      event.preventDefault();
      dialog.close("confirm");
    });
    dialog.addEventListener("close", () => {
      if (dialog.open || !_confirmCallbacks.has(dialog)) return;
      const rv = dialog.returnValue;
      dialog.returnValue = "";
      const cb = _confirmCallbacks.get(dialog);
      _confirmCallbacks.delete(dialog);
      if (rv === "confirm" && typeof cb === "function") {
        cb();
      }
    });
  }

  if (dialog.open) {
    _confirmCallbacks.delete(dialog);
    dialog.close("cancel");
  }

  const resolvedOkLabel = okLabel || "Bestätigen";
  titleEl.textContent = title ?? "";
  textEl.textContent = text ?? "";
  okBtn.textContent = resolvedOkLabel;
  okBtn.value = "confirm";
  okBtn.classList.toggle("btn-destructive", Boolean(destructive));
  okBtn.classList.toggle("btn-primary", !destructive);
  okBtn.setAttribute("aria-label", resolvedOkLabel);
  cancelBtn.value = "cancel";
  cancelBtn.setAttribute("autofocus", "");

  _confirmCallbacks.set(dialog, typeof onConfirm === "function" ? onConfirm : null);
  dialog.returnValue = "";
  dialog.showModal();
  cancelBtn.focus();
  return true;
}

export function openAdminDialog(onUnlocked) {
  if (!state.allowPin && !state.isAdmin) {
    showToast("Admin-PIN nur im lokalen Heimnetzwerk verfügbar (Cloudflare Access aktiv)", true);
    return;
  }
  const pinDialog = document.getElementById("admin-pin-dialog");
  const pinInput = document.getElementById("input-admin-pin");
  if (!pinDialog || pinDialog.open) return;
  state.pendingAdminCallback = onUnlocked || null;
  if (pinInput) pinInput.value = state.adminPin || "";
  pinDialog.showModal();
  if (pinInput) pinInput.focus();
}

const _boundPinDialogs = new WeakSet();

export function initPinDialog() {
  const pinDialog = document.getElementById("admin-pin-dialog");
  const pinInput = document.getElementById("input-admin-pin");
  const pinForm = document.getElementById("admin-pin-form");

  bindDialogLightDismiss(pinDialog);

  if (pinDialog && !_boundPinDialogs.has(pinDialog)) {
    _boundPinDialogs.add(pinDialog);
    const closePinBtn = document.getElementById("btn-close-pin-dialog");
    const cancelPinBtn = document.getElementById("btn-cancel-pin");
    if (closePinBtn) {
      closePinBtn.addEventListener("click", () => pinDialog.close());
    }
    if (cancelPinBtn) {
      cancelPinBtn.addEventListener("click", () => pinDialog.close());
    }
  }

  if (pinForm && !pinForm.dataset.pinFormBound) {
    pinForm.dataset.pinFormBound = "1";
    pinForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const entered = pinInput ? pinInput.value.trim() : "";
      if (!/^\d{4}$/.test(entered)) {
        showToast("Bitte eine 4-stellige numerische Admin-PIN eingeben", true);
        return;
      }
      try {
        const resp = await fetch("/api/admin/verify", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ pin: entered }),
        });
        const data = await resp.json().catch(() => ({}));
        if (resp.status === 429) {
          if (pinDialog) pinDialog.close();
          showToast(
            data.error || "Zu viele Fehlversuche – PIN-Eingabe für 15 Minuten gesperrt",
            true
          );
          return;
        }
        if (resp.ok && data.is_admin) {
          state.adminPin = entered;
          state.pinVerifiedLan = true;
          state.isAdmin = true;
          sessionStorage.setItem("wem_admin_pin", entered);
          syncAdminRoleUI();
          if (pinDialog) pinDialog.close();
          showToast("Admin-Modus freigeschaltet", false);
          if (typeof state.pendingAdminCallback === "function") {
            const cb = state.pendingAdminCallback;
            state.pendingAdminCallback = null;
            cb();
          }
        } else {
          state.adminPin = "";
          state.pinVerifiedLan = false;
          sessionStorage.removeItem("wem_admin_pin");
          syncAdminRoleUI();
          showToast(data.error || "Ungültige 4-stellige Admin-PIN", true);
        }
      } catch (_) {
        showToast("Verbindungsfehler bei der PIN-Prüfung", true);
      }
    });
  }

  // Keep direct binding for legacy `#btn-admin-badge` (and `#sb-admin-btn` if unbound);
  // elements with `data-action="admin"` are handled via Wave 1B delegation to `handleAdminBadgeClick`.
  for (const btnId of ["btn-admin-badge", "sb-admin-btn"]) {
    const adminBtn = document.getElementById(btnId);
    if (
      adminBtn &&
      !adminBtn.hasAttribute("data-action") &&
      adminBtn.dataset.adminBound !== "1"
    ) {
      adminBtn.dataset.adminBound = "1";
      adminBtn.addEventListener("click", handleAdminBadgeClick);
    }
  }
}

export async function verifyStoredPinOnBoot() {
  if (!state.adminPin) {
    syncAdminRoleUI();
    return;
  }
  try {
    const resp = await fetch("/api/admin/verify", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ pin: state.adminPin }),
    });
    const data = await resp.json().catch(() => ({}));
    if (resp.ok && data.is_admin) {
      state.pinVerifiedLan = true;
      state.isAdmin = true;
      syncAdminRoleUI();
    } else {
      sessionStorage.removeItem("wem_admin_pin");
      state.adminPin = "";
      state.pinVerifiedLan = false;
      state.isAdmin = false;
      syncAdminRoleUI();
    }
  } catch (_) {
    syncAdminRoleUI();
  }
}

export function initExportDialog() {
  const fullExportDialog = document.getElementById("full-export-dialog");
  bindDialogLightDismiss(fullExportDialog);
}

let _copyResetTimer = null;

function resetCopyButtonState() {
  if (_copyResetTimer) {
    clearTimeout(_copyResetTimer);
    _copyResetTimer = null;
  }
  const copyText = document.getElementById("btn-copy-text");
  const copyBtn = document.getElementById("btn-copy-export");
  if (copyText) copyText.textContent = "Kopieren";
  if (copyBtn) copyBtn.classList.remove("is-copied");
}

export async function copyMarkdownExport() {
  const codeEl = document.getElementById("full-export-code");
  if (!codeEl) return;
  const text = codeEl.textContent || "";
  let copied = false;
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text);
      copied = true;
    } catch (_) {}
  }
  if (!copied) {
    const host = (codeEl.closest && codeEl.closest("dialog[open]")) || document.body;
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.setAttribute("readonly", "");
    textarea.style.position = "fixed";
    textarea.style.top = "0";
    textarea.style.opacity = "0";
    host.appendChild(textarea);
    try {
      textarea.select();
      copied = document.execCommand("copy");
    } catch (_) {
    } finally {
      textarea.remove();
    }
  }
  if (copied) {
    const copyText = document.getElementById("btn-copy-text");
    const copyBtn = document.getElementById("btn-copy-export");
    if (_copyResetTimer) clearTimeout(_copyResetTimer);
    if (copyText) copyText.textContent = "✓ Kopiert!";
    if (copyBtn) copyBtn.classList.add("is-copied");
    showToast("Voll-Export in Zwischenablage kopiert", false);
    _copyResetTimer = setTimeout(() => {
      _copyResetTimer = null;
      if (copyText) copyText.textContent = "Kopieren";
      if (copyBtn) copyBtn.classList.remove("is-copied");
    }, 2000);
  } else {
    showToast("Kopieren nicht unterstützt — Text manuell markieren", true);
  }
}

export async function openFullExportModal(fresh = true) {
  const fullExportDialog = document.getElementById("full-export-dialog");
  if (!fullExportDialog) return;
  resetCopyButtonState();
  const codeEl = document.getElementById("full-export-code");
  const metaEl = document.getElementById("full-export-meta");
  const statusEl = document.getElementById("full-export-status");

  if (codeEl)
    codeEl.textContent =
      "Frischer Telemetrie-Poll wird vom Weishaupt Kessel abgefragt...\nBitte kurz warten...";
  if (metaEl) metaEl.textContent = "CAPI Bus (<boiler-ip>:80) wird abgefragt...";
  if (statusEl) statusEl.textContent = "Polling...";

  fullExportDialog.showModal();

  if (fresh) {
    try {
      const resp = await fetch("/api/poll", {
        method: "POST",
        headers: getAuthHeaders(false, true),
        body: JSON.stringify({}),
      });

      if (resp.status === 429 || resp.status === 503) {
        const data = await resp.json().catch(() => ({}));
        if (data.cached_markdown && codeEl) {
          codeEl.textContent = data.cached_markdown;
          if (metaEl) {
            metaEl.textContent =
              resp.status === 429
                ? `Bus-Schutz aktiv • Letzter Snapshot (${data.cached_data_points_count || 45} Datenpunkte)`
                : `Kessel-Poll eingeschränkt • Letzter Snapshot (${data.cached_data_points_count || 45} Datenpunkte)`;
          }
          if (statusEl) statusEl.textContent = "Cache-Snapshot";
          showToast(data.error || "Zeige vorherigen Snapshot", true);
          return;
        }
        showToast(data.error || "Live-Poll fehlgeschlagen – lade Cache-Snapshot", true);
      } else if (resp.ok) {
        const data = await resp.json().catch(() => ({}));
        if (data.markdown && codeEl) {
          codeEl.textContent = data.markdown;
          if (metaEl)
            metaEl.textContent = `${data.data_points_count || 45} Datenpunkte exportiert • ${new Date().toLocaleTimeString()}`;
          if (statusEl) statusEl.textContent = "✓ Live-Poll";
          return;
        }
      }
    } catch (err) {
      console.warn("Fresh poll failed, falling back to export endpoint:", err);
    }
  }

  // Fallback: fetch latest export from /api/export?format=markdown&json=1
  try {
    const resp = await fetch("/api/export?format=markdown&json=1", {
      headers: getAuthHeaders(false, false),
    });
    if (resp.ok) {
      const data = await resp.json().catch(() => ({}));
      if (data.markdown && codeEl) {
        codeEl.textContent = data.markdown;
        if (metaEl)
          metaEl.textContent = `${data.data_points_count || 45} Datenpunkte • Letzter Datenbank-Stand`;
        if (statusEl) statusEl.textContent = "Offline-Stand";
        return;
      }
    }
  } catch (_) {}

  if (codeEl)
    codeEl.textContent =
      "Fehler beim Laden des Voll-Exports. Bitte Verbindung zum Kessel prüfen.";
  if (metaEl) metaEl.textContent = "Verbindungsfehler";
  if (statusEl) statusEl.textContent = "Fehler";
}
