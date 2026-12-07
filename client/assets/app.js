/* Weishaupt WEM Smart Heating PWA Client (Modular Vanilla ES6 + uPlot) */

import {
  fetchAndRenderAnalytics,
  renderHeatingEfficiency,
  renderUplotChart,
  renderWemEnergyArchive,
} from "./js/analytics.js?v=37";
import {
  renderHeatingCurve,
  selectCurvePreset,
  syncDialGradient,
  updateDialDisplay,
} from "./js/curve.js?v=37";
import {
  copyMarkdownExport,
  handleAdminBadgeClick,
  initExportDialog,
  initPinDialog,
  openAdminDialog,
  openConfirmDialog,
  openFullExportModal,
  verifyStoredPinOnBoot,
} from "./js/dialogs.js?v=37";
import { initHelpDialog, openHelpTopic } from "./js/help.js?v=37";
import { initHydraulics } from "./js/hydraulics.js?v=37";
import {
  applyLivePayload,
  fetchDiagnostics,
  fetchLive,
  initSystemEventForm,
  requestDhwPushToggle,
  requestModeChange,
  sendControl,
} from "./js/live.js?v=37";
import {
  sendTestPush,
  subscribeToPush,
  updatePushStatusUI,
} from "./js/push.js?v=37";
import { fetchSchedule, initScheduleTabs } from "./js/schedule.js?v=37";
import {
  getAuthHeaders,
  setHeaderOffline,
  showToast,
  state,
} from "./js/state.js?v=37";
import {
  applyTheme,
  initTheme,
  registerThemeListener,
} from "./js/theme.js?v=37";

registerThemeListener(() => {
  if (state.lastHistoryData) {
    renderUplotChart(state.lastHistoryData);
  }
});
registerThemeListener(syncDialGradient);
registerThemeListener(renderHeatingCurve);

const TAB_TITLES = {
  dashboard: "Übersicht",
  circuits: "Heizkurve",
  analytics: "Analyse",
  diagnostics: "Diagnose",
};

function initEvents() {
  initTheme();
  initPinDialog();
  initHelpDialog();
  initExportDialog();
  initScheduleTabs();
  initSystemEventForm();

  // Contextual ? Help Buttons (delegated listener)
  document.addEventListener("click", (e) => {
    const btn =
      e.target && e.target.closest ? e.target.closest("button[data-help-topic]") : null;
    if (!btn) return;
    e.preventDefault();
    e.stopPropagation();
    const topicKey = btn.getAttribute("data-help-topic");
    if (topicKey) openHelpTopic(topicKey);
  });

  // Alert Acknowledge / Mute Button
  const ackBtn = document.getElementById("btn-ack-warning");
  if (ackBtn) {
    ackBtn.addEventListener("click", async (e) => {
      e.preventDefault();
      const code = ackBtn.dataset.alertCode;
      if (!code) return;
      try {
        const resp = await fetch("/api/alerts/ack", {
          method: "POST",
          headers: {
            ...getAuthHeaders(false),
            "Content-Type": "application/json",
          },
          body: JSON.stringify({ code: code, action: "ack" }),
        });
        if (resp.ok) {
          ackBtn.textContent = "Quittiert ✓";
          ackBtn.disabled = true;
          ackBtn.className = "btn-secondary btn-ack is-acked";
          fetchLive();
        } else {
          const errData = await resp.json().catch(() => ({}));
          showToast(errData.error || "Quittieren fehlgeschlagen", true);
        }
      } catch (err) {
        console.error("Alert acknowledgement failed:", err);
        showToast("Quittieren fehlgeschlagen (Netzwerkfehler)", true);
      }
    });
  }

  // Push Subscription & Test Buttons
  const pushSubBtn = document.getElementById("btn-push-subscribe");
  if (pushSubBtn) {
    pushSubBtn.addEventListener("click", subscribeToPush);
  }
  const pushTestBtn = document.getElementById("btn-push-test");
  if (pushTestBtn) {
    pushTestBtn.addEventListener("click", sendTestPush);
  }

  // Permission request on banner tap
  const bannerEl = document.getElementById("dash-system-status-banner");
  if (bannerEl && "Notification" in window && Notification.permission === "default") {
    bannerEl.addEventListener(
      "click",
      () => {
        Notification.requestPermission().catch(() => {});
      },
      { once: true }
    );
  }

  // Dual Navigation Tabs (Desktop Sidebar + Mobile Floating Tab Bar)
  document.querySelectorAll("button[data-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.getAttribute("data-tab") || "dashboard";
      if (state.activeTab === target) return;
      state.activeTab = target;

      const updateViews = () => {
        document.querySelectorAll(".tab-view").forEach((sec) => {
          const isTarget = sec.id === `view-${target}`;
          sec.hidden = !isTarget;
          sec.classList.toggle("is-active", isTarget);
        });
        document.querySelectorAll("button[data-tab]").forEach((b) => {
          const active = b.getAttribute("data-tab") === target;
          if (active) {
            b.setAttribute("aria-current", "page");
          } else {
            b.removeAttribute("aria-current");
          }
          b.classList.toggle("is-active", active);
        });
        const hdrTitle = document.getElementById("hdr-title");
        if (hdrTitle) {
          hdrTitle.textContent = TAB_TITLES[target] || "Übersicht";
        }
        window.scrollTo({ top: 0, behavior: "instant" });
        if (target === "circuits") {
          renderHeatingCurve();
          fetchSchedule();
        }
        if (target === "analytics") {
          requestAnimationFrame(() => {
            fetchAndRenderAnalytics();
          });
        }
        if (target === "diagnostics") fetchDiagnostics();
      };

      if (
        document.startViewTransition &&
        !window.matchMedia("(prefers-reduced-motion: reduce)").matches
      ) {
        document.startViewTransition(updateViews);
      } else {
        updateViews();
      }
    });
  });

  // Room Temp Steppers
  const minusBtn = document.getElementById("tempMinus");
  const plusBtn = document.getElementById("tempPlus");
  const applyRoomBtn = document.getElementById("btn-apply-room-temp");
  if (minusBtn) {
    minusBtn.addEventListener("click", () => updateDialDisplay(state.targetRoomTemp - 0.5, false));
  }
  if (plusBtn) {
    plusBtn.addEventListener("click", () => updateDialDisplay(state.targetRoomTemp + 0.5, false));
  }
  if (applyRoomBtn) {
    applyRoomBtn.addEventListener("click", () => {
      let activePreset = "normal";
      if (state.activeModeSlug === "komfort") {
        activePreset = "komfort";
      } else if (state.activeModeSlug === "eco") {
        activePreset = "absenk";
      } else {
        const status = (state.activeStatusLabel || "").toLowerCase();
        if (status.includes("komfort")) {
          activePreset = "komfort";
        } else if (status.includes("absenk") || status.includes("eco")) {
          activePreset = "absenk";
        } else {
          activePreset = "normal";
        }
      }
      sendControl("room_temp", state.targetRoomTemp, activePreset);
    });
  }

  const cancelRoomBtn = document.getElementById("btn-cancel-room-temp");
  if (cancelRoomBtn) {
    cancelRoomBtn.addEventListener("click", () => {
      updateDialDisplay(state.serverRoomTemp, true);
    });
  }

  // Touch/Pointer Drag on Dial Wheel
  const dialSurface = document.getElementById("dial-touch-surface");
  if (dialSurface) {
    let isDragging = false;
    function handleDialPointer(e) {
      const rect = dialSurface.getBoundingClientRect();
      const cx = rect.left + rect.width / 2;
      const cy = rect.top + rect.height / 2;
      const dx = e.clientX - cx;
      const dy = e.clientY - cy;
      let deg = Math.atan2(dy, dx) * (180 / Math.PI);
      if (deg < 0) deg += 360;
      let sweep = (deg - 135 + 360) % 360;
      if (sweep > 270) {
        sweep = sweep < 315 ? 270 : 0;
      }
      const pct = sweep / 270;
      const temp = 16.0 + pct * 9.0;
      const rounded = Math.round(temp * 2) / 2;
      const clamped = Math.max(16.0, Math.min(25.0, rounded));
      if (clamped !== state.targetRoomTemp) {
        if (typeof navigator !== "undefined" && navigator.vibrate) {
          try {
            navigator.vibrate(5);
          } catch (_) {}
        }
        updateDialDisplay(clamped, false);
      }
    }

    dialSurface.addEventListener("pointerdown", (e) => {
      if (e.target.closest("button")) return;
      isDragging = true;
      try {
        dialSurface.setPointerCapture(e.pointerId);
      } catch (_) {}
      handleDialPointer(e);
    });
    dialSurface.addEventListener("pointermove", (e) => {
      if (!isDragging) return;
      handleDialPointer(e);
    });
    const stopDrag = (e) => {
      if (isDragging) {
        isDragging = false;
        if (e && e.pointerId !== undefined) {
          try {
            dialSurface.releasePointerCapture(e.pointerId);
          } catch (_) {}
        }
      }
    };
    dialSurface.addEventListener("pointerup", stopDrag);
    dialSurface.addEventListener("pointercancel", stopDrag);
    dialSurface.addEventListener("lostpointercapture", stopDrag);
    dialSurface.addEventListener("keydown", (e) => {
      let nextTemp = null;
      if (e.key === "ArrowRight" || e.key === "ArrowUp") nextTemp = state.targetRoomTemp + 0.5;
      else if (e.key === "ArrowLeft" || e.key === "ArrowDown") nextTemp = state.targetRoomTemp - 0.5;
      else if (e.key === "PageUp") nextTemp = state.targetRoomTemp + 1.0;
      else if (e.key === "PageDown") nextTemp = state.targetRoomTemp - 1.0;
      else if (e.key === "Home") nextTemp = 16.0;
      else if (e.key === "End") nextTemp = 25.0;
      if (nextTemp !== null) {
        e.preventDefault();
        updateDialDisplay(nextTemp, false);
      }
    });
  }

  // Operating Mode Buttons (confirmation-guarded)
  document.querySelectorAll(".mode-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const mode = btn.getAttribute("data-mode");
      if (mode) requestModeChange(mode);
    });
  });

  // DHW 1x Push (guarded via confirmation modal)
  const dhwBtn = document.getElementById("dhwBoostBtn");
  if (dhwBtn) {
    dhwBtn.addEventListener("click", requestDhwPushToggle);
  }

  // Dual-Action Delegation (Mobile Header + Desktop Sidebar + Export Triggers)
  async function handleManualPoll() {
    const icons = document.querySelectorAll('#icon-sync, #sb-poll-icon, [data-action="poll"] svg');
    icons.forEach((icon) => icon.classList.add("is-spinning"));
    try {
      const resp = await fetch("/api/poll", {
        method: "POST",
        headers: getAuthHeaders(false, true),
        body: JSON.stringify({}),
      });
      if (resp.status === 429) {
        const errData = await resp.json().catch(() => ({}));
        showToast(errData.error || "Bitte kurz zwischen manuellen Abfragen warten", true);
        setTimeout(() => icons.forEach((icon) => icon.classList.remove("is-spinning")), 500);
        return;
      }
      if (!resp.ok) {
        showToast("Fehler bei der Kessel-Abfrage", true);
        setTimeout(() => icons.forEach((icon) => icon.classList.remove("is-spinning")), 500);
        return;
      }
    } catch (_) {
      showToast("Verbindungsfehler beim Aktualisieren", true);
      setTimeout(() => icons.forEach((icon) => icon.classList.remove("is-spinning")), 500);
      return;
    }
    await fetchLive();
    if (state.activeTab === "analytics") fetchAndRenderAnalytics();
    if (state.activeTab === "diagnostics") fetchDiagnostics();
    showToast("Messwerte von der Heizung aktualisiert", false);
    setTimeout(() => icons.forEach((icon) => icon.classList.remove("is-spinning")), 500);
  }

  document.addEventListener("click", (e) => {
    const actionBtn =
      e.target && e.target.closest ? e.target.closest("[data-action]") : null;
    if (!actionBtn) return;
    const action = actionBtn.getAttribute("data-action");
    if (action === "poll") {
      e.preventDefault();
      handleManualPoll();
    } else if (action === "admin") {
      e.preventDefault();
      handleAdminBadgeClick();
    } else if (action === "export") {
      e.preventDefault();
      openFullExportModal(true);
    }
  });

  const copyExportBtn = document.getElementById("btn-copy-export");
  if (copyExportBtn) {
    copyExportBtn.addEventListener("click", copyMarkdownExport);
  }

  // Multi-Preset Heating Curve Switcher Event Listeners
  document.querySelectorAll(".curve-preset-btn, .card-preset-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const p = btn.getAttribute("data-curve-preset");
      if (p) selectCurvePreset(p);
    });
  });

  // Heating Curve Steppers
  const sMinus = document.getElementById("btn-steep-minus");
  const sPlus = document.getElementById("btn-steep-plus");
  const oMinus = document.getElementById("btn-offset-minus");
  const oPlus = document.getElementById("btn-offset-plus");
  if (sMinus) {
    sMinus.addEventListener("click", () => {
      const pKey = state.selectedCurvePreset || "normal";
      const cur = state.curvePresets[pKey];
      if (!cur || cur.steepness == null) return;
      cur.steepness = Math.max(0.2, Math.min(3.5, +(cur.steepness - 0.05).toFixed(2)));
      renderHeatingCurve();
    });
  }
  if (sPlus) {
    sPlus.addEventListener("click", () => {
      const pKey = state.selectedCurvePreset || "normal";
      const cur = state.curvePresets[pKey];
      if (!cur || cur.steepness == null) return;
      cur.steepness = Math.max(0.2, Math.min(3.5, +(cur.steepness + 0.05).toFixed(2)));
      renderHeatingCurve();
    });
  }
  if (oMinus) {
    oMinus.addEventListener("click", () => {
      const pKey = state.selectedCurvePreset || "normal";
      const cur = state.curvePresets[pKey];
      if (!cur || cur.steepness == null) return;
      cur.offset = Math.max(-10.0, Math.min(10.0, +((cur.offset || 0) - 0.5).toFixed(1)));
      renderHeatingCurve();
    });
  }
  if (oPlus) {
    oPlus.addEventListener("click", () => {
      const pKey = state.selectedCurvePreset || "normal";
      const cur = state.curvePresets[pKey];
      if (!cur || cur.steepness == null) return;
      cur.offset = Math.max(-10.0, Math.min(10.0, +((cur.offset || 0) + 0.5).toFixed(1)));
      renderHeatingCurve();
    });
  }

  const saveCurveBtn = document.getElementById("btn-save-curve");
  if (saveCurveBtn) {
    saveCurveBtn.addEventListener("click", () => {
      const pKey = state.selectedCurvePreset || "normal";
      const cur = state.curvePresets[pKey];
      if (!cur || cur.steepness == null) {
        showToast("Kennlinie wird noch geladen", true);
        return;
      }
      const payload = {
        preset: pKey,
        mode: pKey,
        steilheit: cur.steepness,
        verschiebung: cur.offset || 0.0,
      };
      if (!state.isAdmin) {
        openAdminDialog(() => sendControl("heating_curve", payload, pKey));
        return;
      }
      sendControl("heating_curve", payload, pKey);
    });
  }

  const rollbackBtn = document.getElementById("btn-rollback-baseline");
  if (rollbackBtn) {
    const doRollback = async () => {
      if (!state.isAdmin) {
        openAdminDialog(doRollback);
        return;
      }
      try {
        const resp = await fetch("/api/rollback", {
          method: "POST",
          headers: getAuthHeaders(true, true),
          body: JSON.stringify({}),
        });
        if (resp.status === 403) {
          state.pinVerifiedLan = false;
          openAdminDialog(doRollback);
          return;
        }
        const data = await resp.json().catch(() => ({}));
        if (resp.ok) {
          if (data.live) {
            applyLivePayload(data.live);
          } else {
            await fetchLive();
          }
          showToast(data.message || "Ursprüngliche Einstellungen wiederhergestellt", false);
        } else {
          showToast(data.error || "Zurücksetzen fehlgeschlagen", true);
        }
      } catch (err) {
        console.error("Rollback failed:", err);
        showToast("Zurücksetzen fehlgeschlagen (Netzwerkfehler)", true);
      }
    };

    rollbackBtn.addEventListener("click", () => {
      openConfirmDialog({
        title: "Auf Hardware-Baseline zurücksetzen?",
        text: "Alle Heizkurven- und Sollwert-Änderungen werden auf die vor dem ersten Eingriff gesicherten Kessel-Werte zurückgesetzt.",
        okLabel: "Baseline wiederherstellen",
        destructive: true,
        onConfirm: () => {
          void doRollback();
        },
      });
    });
  }

  function syncPressedGroup(selector, isActiveFn) {
    document.querySelectorAll(selector).forEach((b) => {
      const active = Boolean(isActiveFn(b));
      b.setAttribute("aria-pressed", String(active));
      b.classList.toggle("is-active", active);
    });
  }

  // Analytics Range Pills
  document.querySelectorAll(".horizon-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.historyRange = btn.getAttribute("data-range") || "24h";
      syncPressedGroup(".horizon-pill", (b) => b.getAttribute("data-range") === state.historyRange);
      fetchAndRenderAnalytics({ historyOnly: true });
    });
  });

  // Heating Efficiency Window Pills (14 Tage | 30 Tage)
  document.querySelectorAll(".eff-window-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      const win = Number(btn.getAttribute("data-eff-window")) === 14 ? 14 : 30;
      state.efficiencyWindow = win;
      state.efficiencySelectedIdx = null;
      syncPressedGroup(".eff-window-pill", (b) => {
        const active = Number(b.getAttribute("data-eff-window")) === win;
        b.classList.toggle("eff-window-pill-active", active);
        return active;
      });
      if (state.lastEfficiencyData) {
        renderHeatingEfficiency(state.lastEfficiencyData);
      }
    });
  });

  // uPlot Mode Pills (Temperaturen | Hydraulik & Brennwert)
  document.querySelectorAll(".uplot-mode-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.uplotMode = btn.getAttribute("data-uplot-mode") || "temps";
      syncPressedGroup(
        ".uplot-mode-pill",
        (b) => b.getAttribute("data-uplot-mode") === state.uplotMode
      );
      if (state.lastHistoryData) renderUplotChart(state.lastHistoryData);
    });
  });

  // Wärmemenge Granularity Pills (Tag | Monat | Jahr)
  document.querySelectorAll(".energy-gran-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.energyGranularity = btn.getAttribute("data-energy-granularity") || "month";
      syncPressedGroup(
        ".energy-gran-pill",
        (b) => b.getAttribute("data-energy-granularity") === state.energyGranularity
      );
      if (state.lastEnergyData) renderWemEnergyArchive(state.lastEnergyData);
    });
  });

  // Wärmemenge Category Pills (Alle | Heizung | Warmwasser)
  document.querySelectorAll(".energy-cat-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.energyCategory = btn.getAttribute("data-energy-cat") || "all";
      syncPressedGroup(
        ".energy-cat-pill",
        (b) => b.getAttribute("data-energy-cat") === state.energyCategory
      );
      if (state.lastEnergyData) renderWemEnergyArchive(state.lastEnergyData);
    });
  });

  // WEM Archive Show 12 vs All Toggle
  const toggleArchiveBtn = document.getElementById("btn-toggle-energy-archive");
  if (toggleArchiveBtn) {
    toggleArchiveBtn.addEventListener("click", () => {
      state.energyArchiveExpanded = state.energyArchiveExpanded || {
        day: false,
        month: false,
        year: false,
      };
      const g = state.energyGranularity || "month";
      state.energyArchiveExpanded[g] = !state.energyArchiveExpanded[g];
      if (state.lastEnergyData) renderWemEnergyArchive(state.lastEnergyData);
    });
  }

  // PWA Foreground Sync & Network Online/Offline Listeners
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
      fetchLive();
      if (state.activeTab === "diagnostics") fetchDiagnostics();
      if (state.activeTab === "analytics") fetchAndRenderAnalytics();
      if (state.activeTab === "circuits") fetchSchedule();
    }
  });

  window.addEventListener("online", () => {
    showToast("Netzwerkverbindung wiederhergestellt", false);
    fetchLive();
  });

  window.addEventListener("offline", () => {
    setHeaderOffline("Offline");
    showToast("Keine Internetverbindung", true);
  });

  // Pull-to-refresh gesture
  const pullIndicator = document.getElementById("pull-refresh-indicator");
  const pullText = document.getElementById("pull-refresh-text");
  if (pullIndicator) {
    let touchStartY = 0;
    let isPulling = false;

    async function executePullRefresh() {
      pullIndicator.classList.add("visible");
      if (pullText) pullText.textContent = "Aktualisiere...";
      if (typeof navigator !== "undefined" && navigator.vibrate) {
        try {
          navigator.vibrate(10);
        } catch (_) {}
      }
      let pollFailed = false;
      try {
        const resp = await fetch("/api/poll", {
          method: "POST",
          headers: getAuthHeaders(false, true),
          body: JSON.stringify({}),
        });
        if (!resp.ok) {
          pollFailed = true;
          const errData = await resp.json().catch(() => ({}));
          const fallbackMsg =
            resp.status === 429
              ? "Bitte kurz zwischen manuellen Abfragen warten"
              : `Abfrage fehlgeschlagen (HTTP ${resp.status})`;
          showToast(errData.error || fallbackMsg, true);
        }
      } catch (_) {
        pollFailed = true;
        showToast("Abfrage fehlgeschlagen (Netzwerkfehler)", true);
      }
      const liveOk = await fetchLive();
      if (state.activeTab === "analytics") fetchAndRenderAnalytics();
      if (state.activeTab === "diagnostics") fetchDiagnostics();
      const ok = !pollFailed && liveOk;
      if (pullText) pullText.textContent = ok ? "Aktualisiert ✓" : "Fehler bei Aktualisierung";
      setTimeout(() => {
        pullIndicator.classList.remove("visible");
        if (pullText) pullText.textContent = "Aktualisieren...";
      }, 500);
    }

    window.addEventListener(
      "touchstart",
      (e) => {
        const blockedTarget =
          e.target && e.target.closest
            ? e.target.closest("#dial-touch-surface, #uplot-container, #eff-chart-surface, dialog[open]")
            : null;
        if (blockedTarget || document.querySelector("dialog[open]")) {
          isPulling = false;
          return;
        }
        if (window.scrollY <= 0 && e.touches.length === 1) {
          touchStartY = e.touches[0].clientY;
          isPulling = true;
        } else {
          isPulling = false;
        }
      },
      { passive: true }
    );

    window.addEventListener(
      "touchmove",
      (e) => {
        if (!isPulling || window.scrollY > 0) return;
        const diff = e.touches[0].clientY - touchStartY;
        if (diff > 50) {
          pullIndicator.classList.add("visible");
        }
      },
      { passive: true }
    );

    window.addEventListener(
      "touchend",
      async (e) => {
        if (!isPulling) return;
        isPulling = false;
        const diff = e.changedTouches[0].clientY - touchStartY;
        if (diff > 70 && window.scrollY <= 0) {
          await executePullRefresh();
        } else {
          pullIndicator.classList.remove("visible");
        }
      },
      { passive: true }
    );
  }

  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/service-worker.js").catch(() => {});
  }
}

async function boot() {
  applyTheme(state.theme, false);
  syncDialGradient();
  initEvents();
  initHydraulics();
  renderHeatingCurve();
  await verifyStoredPinOnBoot();
  updatePushStatusUI();
  await fetchLive();
  setInterval(fetchLive, 15000);
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", boot);
} else {
  boot();
}
