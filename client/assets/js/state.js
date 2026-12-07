/* Shared client state and DOM/formatting utilities. */

export const state = (globalThis.__PWA_HEIZUNG_STATE__ =
  globalThis.__PWA_HEIZUNG_STATE__ || {
    theme: localStorage.getItem("pwa_theme") || "system",
    activeTab: "dashboard",
    historyRange: "24h",
    energyGranularity: "month",
    energyCategory: "all",
    activeModeSlug: "auto",
    activeStatusLabel: "Normal",
    isAdmin: false,
    allowPin: true,
    pinVerifiedLan: false,
    adminPin: sessionStorage.getItem("wem_admin_pin") || "",
    pendingAdminCallback: null,
    targetRoomTemp: 21.0,
    serverRoomTemp: 21.0,
    outdoorTemp: 12.8,
    wwPushActive: false,
    hydSelectedNode: "kessel",
    selectedCurvePreset: "normal",
    userHasSelectedPreset: false,
    curvePresets: {
      komfort: { steepness: null, offset: 0.0, targetFlow: null, roomTarget: null },
      normal: { steepness: null, offset: 0.0, targetFlow: null, roomTarget: null },
      absenk: { steepness: null, offset: 0.0, targetFlow: null, roomTarget: null },
    },
    schedCircuit: "hk1",
    uplotMode: "temps",
    uplotInstance: null,
    lastHistoryData: null,
    lastEnergyData: null,
    lastEfficiencyData: null,
    efficiencyWindow: 30,
    efficiencySelectedIdx: null,
    energyArchiveExpanded: { day: false, month: false, year: false },
  });

export function setHeaderOffline(statusLabel) {
  const label = statusLabel || "Offline";
  const onlinePill = document.getElementById("hdr-online-pill");
  const statusDot = document.getElementById("hdr-status-dot");
  const subtitle = document.getElementById("hdr-subtitle");

  if (onlinePill) {
    onlinePill.textContent = label;
    onlinePill.classList.remove("is-online", "is-delayed");
    onlinePill.classList.add("is-offline");
  }

  if (statusDot) {
    statusDot.hidden = false;
    statusDot.classList.remove("is-hidden", "is-online", "is-delayed", "is-warning");
    statusDot.classList.add("is-offline");
  }

  if (subtitle) {
    subtitle.textContent = "Verbindung unterbrochen";
  }

  const deskSub = document.getElementById("desk-sub");
  if (deskSub) {
    deskSub.textContent = "WTC-GW · Verbindung unterbrochen";
  }

  const sbStatusDot = document.getElementById("sb-status-dot");
  if (sbStatusDot) {
    sbStatusDot.classList.remove("is-online", "is-delayed", "is-warning");
    sbStatusDot.classList.add("is-offline");
  }

  const sbStatusText = document.getElementById("sb-status-text");
  if (sbStatusText) {
    sbStatusText.textContent = `${label} · Verbindung unterbrochen`;
    sbStatusText.classList.add("is-offline");
  }

  const sbBurner = document.getElementById("sb-burner");
  if (sbBurner) sbBurner.textContent = "–";
  const sbVlrl = document.getElementById("sb-vlrl");
  if (sbVlrl) sbVlrl.textContent = "–";
  const sbPress = document.getElementById("sb-press");
  if (sbPress) sbPress.textContent = "–";
}

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

let toastTimer = null;
export function showToast(msg, isError) {
  const toast = document.getElementById("app-toast");
  if (!toast) return;
  const text = document.getElementById("app-toast-text");
  if (toastTimer) clearTimeout(toastTimer);
  if (text) {
    text.textContent = msg;
  } else {
    toast.textContent = msg;
  }

  toast.classList.toggle("is-error", Boolean(isError));
  toast.style.removeProperty("background-color");
  toast.classList.add("is-visible");
  toastTimer = setTimeout(() => {
    toast.classList.remove("is-visible");
  }, 3200);
}

export function fmtDe(val, digits = 1, fallback = "–") {
  if (
    val === null ||
    val === undefined ||
    val === "" ||
    (typeof val === "string" && val.trim() === "") ||
    typeof val === "boolean" ||
    !Number.isFinite(Number(val))
  ) {
    return fallback;
  }
  return Number(val).toFixed(digits).replace(".", ",");
}

export function getAuthHeaders(includePin = false, hasBody = false) {
  const headers = { Accept: "application/json" };
  if (hasBody) {
    headers["Content-Type"] = "application/json";
  }
  if (includePin && state.adminPin) {
    headers["X-Admin-Pin"] = state.adminPin;
  }
  return headers;
}

const _lightDismissDialogs = new WeakSet();

export function bindDialogLightDismiss(dialog, closeArg) {
  if (!dialog || "closedBy" in HTMLDialogElement.prototype) return;
  if (_lightDismissDialogs.has(dialog)) return;
  _lightDismissDialogs.add(dialog);

  const isOutsideDialog = (event) => {
    const rect = dialog.getBoundingClientRect();
    return (
      event.clientX < rect.left ||
      event.clientX > rect.right ||
      event.clientY < rect.top ||
      event.clientY > rect.bottom
    );
  };

  let pressedOutside = false;

  dialog.addEventListener("pointerdown", (event) => {
    if (!dialog.open || event.target !== dialog) {
      pressedOutside = false;
      return;
    }
    if (event.pointerType === "mouse" && event.button !== 0) {
      pressedOutside = false;
      return;
    }
    pressedOutside = isOutsideDialog(event);
  });

  dialog.addEventListener("pointerup", (event) => {
    const shouldClose =
      pressedOutside &&
      dialog.open &&
      event.target === dialog &&
      isOutsideDialog(event);
    pressedOutside = false;
    if (!shouldClose) return;
    if (closeArg !== undefined) {
      dialog.close(closeArg);
    } else {
      dialog.close();
    }
  });

  dialog.addEventListener("pointercancel", () => {
    pressedOutside = false;
  });

  dialog.addEventListener("close", () => {
    pressedOutside = false;
  });
}

// Smooth numeric ticker tween helper
const _activeTweens = new WeakMap();

export function animateNumericValue(element, rawVal, formatFn, durationMs = 400) {
  if (!element) return;
  if (rawVal === null || rawVal === undefined || isNaN(Number(rawVal))) {
    if (formatFn) element.textContent = formatFn(rawVal);
    return;
  }
  const targetNum = Number(rawVal);

  const prefersReducedMotion =
    typeof window !== "undefined" &&
    window.matchMedia &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  const curVal =
    element.dataset.numericValue !== undefined
      ? parseFloat(element.dataset.numericValue)
      : parseFloat(element.textContent.replace(",", "."));

  element.dataset.numericValue = String(targetNum);

  if (prefersReducedMotion || isNaN(curVal) || Math.abs(curVal - targetNum) < 0.001) {
    element.textContent = formatFn ? formatFn(targetNum) : String(targetNum);
    return;
  }

  const existing = _activeTweens.get(element);
  if (existing) cancelAnimationFrame(existing);

  const startTime = performance.now();
  const startVal = curVal;
  const diff = targetNum - startVal;

  function step(now) {
    const elapsed = now - startTime;
    const progress = Math.min(1, elapsed / durationMs);
    const ease = 1 - Math.pow(1 - progress, 3);
    const current = startVal + diff * ease;

    element.textContent = formatFn ? formatFn(current) : current.toFixed(1);

    if (progress < 1) {
      const id = requestAnimationFrame(step);
      _activeTweens.set(element, id);
    } else {
      _activeTweens.delete(element);
      element.textContent = formatFn ? formatFn(targetNum) : String(targetNum);
    }
  }

  const id = requestAnimationFrame(step);
  _activeTweens.set(element, id);
}
