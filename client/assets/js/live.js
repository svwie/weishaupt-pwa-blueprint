/* Live payload hydration, diagnostics, and HK1/control dispatcher. */

import {
  renderHeatingCurve,
  syncDialGradient,
  updateCurvePresetSelectionUI,
  updateDialDisplay,
} from "./curve.js?v=37";
import {
  openAdminDialog,
  openConfirmDialog,
  syncAdminRoleUI,
} from "./dialogs.js?v=37";
import {
  initHydraulics,
  isDhwCharging,
  renderHydraulics,
} from "./hydraulics.js?v=37";
import { updatePushStatusUI } from "./push.js?v=37";
import {
  animateNumericValue,
  escapeHtml,
  fmtDe,
  getAuthHeaders,
  setHeaderOffline,
  showToast,
  state,
} from "./state.js?v=37";

let lastSystemSeverity = "ok";
let lastAlertCode = "OK";
let hydInitialized = false;

function formatDeDecimalText(rawText) {
  return String(rawText ?? "").replace(/(\d)\.(\d)/g, "$1,$2");
}

function setSvgVisibility(el, visible) {
  if (!el) return;
  const hide = !visible;
  el.classList.toggle("is-hidden", hide);
  if (hide) {
    el.setAttribute("hidden", "");
  } else {
    el.removeAttribute("hidden");
  }
}

function handleSystemAlerts(sysStatus) {
  if (!sysStatus) return;
  const currentSeverity = sysStatus.severity || "ok";
  const currentCode = sysStatus.code || "OK";
  const isMuted = Boolean(sysStatus.is_muted);

  // Trigger notification on state transition to warning/error if code is not muted
  if (
    (currentSeverity === "error" || currentSeverity === "warning") &&
    !isMuted &&
    (currentSeverity !== lastSystemSeverity || currentCode !== lastAlertCode)
  ) {
    if ("Notification" in window && Notification.permission === "granted") {
      try {
        new Notification(sysStatus.title || "Heizungs-Warnung", {
          body: sysStatus.hint || "Statusänderung festgestellt",
          icon: "/assets/icons/weishaupt-flame.svg",
        });
      } catch (_) {}
    }
  }

  lastSystemSeverity = currentSeverity;
  lastAlertCode = currentCode;
}

export function applyLivePayload(data) {
  if (!data) return;
  state.isAdmin = Boolean((data.auth && data.auth.is_admin) || state.pinVerifiedLan);
  state.allowPin =
    data.auth && data.auth.allow_pin !== undefined ? Boolean(data.auth.allow_pin) : true;
  syncAdminRoleUI();

  const t = data.telemetry || {};
  const kpis = data.kpis || {};
  const hk1 = data.hk1 || {};
  const ww = data.ww || {};
  const wtc = data.wtc || {};

  const onlinePill = document.getElementById("hdr-online-pill");
  const statusDot = document.getElementById("hdr-status-dot");
  const subtitle = document.getElementById("hdr-subtitle");
  const sbStatusDot = document.getElementById("sb-status-dot");
  const sbStatusText = document.getElementById("sb-status-text");
  const ageDisplay =
    data.age_s != null && data.age_s < 900000
      ? `vor ${Math.max(0, data.age_s)}s`
      : "Verzögert";
  const ageDisplaySpaced =
    data.age_s != null && data.age_s < 900000
      ? `vor ${Math.max(0, data.age_s)} s`
      : "Verzögert";
  const nominalKw = Math.round(kpis.nominal_power_kw || 15);
  const deskSub = document.getElementById("desk-sub");
  if (deskSub) {
    deskSub.textContent = `WTC-GW ${nominalKw} kW · Witterungsgeführt · letzter Poll ${ageDisplaySpaced}`;
  }
  if (data.boiler_online) {
    if (onlinePill) {
      onlinePill.textContent = "Online";
      onlinePill.classList.remove("is-delayed", "is-offline");
      onlinePill.classList.add("is-online");
    }
    if (statusDot) {
      statusDot.hidden = false;
      statusDot.classList.remove("is-hidden", "is-delayed", "is-warning", "is-error", "is-offline");
      statusDot.classList.add("is-online");
    }
    if (subtitle) {
      subtitle.textContent = `WTC-GW • ${nominalKw} kW • ${ageDisplay}`;
    }
    if (sbStatusDot) {
      sbStatusDot.classList.remove("is-delayed", "is-warning", "is-error", "is-offline");
      sbStatusDot.classList.add("is-online");
    }
    if (sbStatusText) {
      sbStatusText.classList.remove("is-offline");
      sbStatusText.textContent = `Online · ${nominalKw} kW · ${ageDisplay}`;
    }
  } else {
    if (onlinePill) {
      onlinePill.textContent = "Verzögert";
      onlinePill.classList.remove("is-online", "is-offline");
      onlinePill.classList.add("is-delayed");
    }
    if (statusDot) {
      statusDot.hidden = false;
      statusDot.classList.remove("is-hidden", "is-online", "is-error", "is-offline");
      statusDot.classList.add("is-delayed", "is-warning");
    }
    if (subtitle) {
      subtitle.textContent = `WTC-GW • ${nominalKw} kW • ${ageDisplay}`;
    }
    if (sbStatusDot) {
      sbStatusDot.classList.remove("is-online", "is-error", "is-offline");
      sbStatusDot.classList.add("is-delayed", "is-warning");
    }
    if (sbStatusText) {
      sbStatusText.classList.remove("is-offline");
      sbStatusText.textContent = `Verzögert · ${nominalKw} kW · ${ageDisplay}`;
    }
  }

  const dhwCharging = isDhwCharging(data);
  const condensingActive =
    typeof kpis.condensing_active === "boolean"
      ? kpis.condensing_active
      : t.ruecklauf_temp != null && Number(t.ruecklauf_temp) < 55.0;

  // Overall System Status Banner (Quiet 1-line strip in nominal state; expands on alert)
  const sysStatus = data.system_status ||
    kpis.system_status || {
      severity: "ok",
      code: "OK",
      title: "Anlagenstatus: Nominal",
      hint: "Alle Komponenten und Anlagendruck im optimalen Bereich.",
      source_module: "System",
      is_muted: false,
      can_mute: false,
    };

  const bannerEl = document.getElementById("dash-system-status-banner");
  const iconOk = document.getElementById("dash-status-icon-ok");
  const iconWarn = document.getElementById("dash-status-icon-warn");
  const iconErr = document.getElementById("dash-status-icon-err");
  const titleEl = document.getElementById("dash-status-title");
  const badgeEl = document.getElementById("dash-status-badge");
  const moduleEl = document.getElementById("dash-status-module");
  const hintEl = document.getElementById("dash-status-hint");
  const ackBtn = document.getElementById("btn-ack-warning");

  if (bannerEl) {
    const severity = sysStatus.severity || "ok";
    const isMuted = Boolean(sysStatus.is_muted);
    const isAlert = severity === "error" || severity === "warning";

    if (isAlert && isMuted) {
      bannerEl.className = "status-strip is-muted";
      setSvgVisibility(iconOk, false);
      setSvgVisibility(iconWarn, severity === "warning");
      setSvgVisibility(iconErr, severity === "error");
      if (badgeEl) {
        badgeEl.className = severity === "error" ? "pill pill-crit" : "pill pill-warn";
        badgeEl.textContent = sysStatus.code || (severity === "error" ? "Störung" : "Warnung");
        badgeEl.hidden = true;
      }
      if (titleEl) {
        titleEl.textContent = sysStatus.title || "Hinweis quittiert";
      }
      if (hintEl) {
        hintEl.textContent = sysStatus.hint || "";
        hintEl.hidden = true;
      }
    } else if (severity === "error") {
      bannerEl.className = "status-strip is-error";
      setSvgVisibility(iconOk, false);
      setSvgVisibility(iconWarn, false);
      setSvgVisibility(iconErr, true);
      if (titleEl) {
        titleEl.textContent = sysStatus.title || "Anlagenstörung";
      }
      if (badgeEl) {
        badgeEl.className = "pill pill-crit";
        badgeEl.textContent = sysStatus.code || "Störung";
        badgeEl.hidden = Boolean(
          sysStatus.code && (sysStatus.title || "").startsWith(sysStatus.code)
        );
      }
      if (hintEl) {
        hintEl.textContent = sysStatus.hint || "";
        hintEl.hidden = !hintEl.textContent;
      }
    } else if (severity === "warning") {
      bannerEl.className = "status-strip is-warning";
      setSvgVisibility(iconOk, false);
      setSvgVisibility(iconWarn, true);
      setSvgVisibility(iconErr, false);
      if (titleEl) {
        titleEl.textContent = sysStatus.title || "Hinweis aktiv";
      }
      if (badgeEl) {
        badgeEl.className = "pill pill-warn";
        badgeEl.textContent = sysStatus.code || "Warnung";
        badgeEl.hidden = Boolean(
          sysStatus.code && (sysStatus.title || "").startsWith(sysStatus.code)
        );
      }
      if (hintEl) {
        hintEl.textContent = sysStatus.hint || "";
        hintEl.hidden = !hintEl.textContent;
      }
    } else {
      bannerEl.className = "status-strip";
      setSvgVisibility(iconOk, true);
      setSvgVisibility(iconWarn, false);
      setSvgVisibility(iconErr, false);
      if (titleEl) {
        const summaryParts = ["✓ Alles optimal"];
        if (t.wasserdruck_bar !== null && t.wasserdruck_bar !== undefined && Number.isFinite(Number(t.wasserdruck_bar))) {
          summaryParts.push(`${fmtDe(t.wasserdruck_bar, 2)} bar`);
        }
        summaryParts.push(
          dhwCharging ? "WW-Ladebetrieb" : condensingActive ? "Brennwert aktiv" : "Heizbetrieb"
        );
        titleEl.textContent = summaryParts.join(" · ");
      }
      if (badgeEl) {
        badgeEl.className = "pill pill-ok";
        badgeEl.textContent = "OK";
        badgeEl.hidden = true;
      }
      if (hintEl) {
        hintEl.textContent = sysStatus.hint || "";
        hintEl.hidden = true;
      }
    }

    if (moduleEl) {
      if (isAlert && !isMuted && sysStatus.source_module && sysStatus.source_module !== "System") {
        moduleEl.textContent = `· ${sysStatus.source_module}`;
        moduleEl.hidden = false;
      } else {
        moduleEl.hidden = true;
      }
    }

    if (ackBtn) {
      if (sysStatus.can_mute && !isMuted) {
        ackBtn.hidden = false;
        ackBtn.disabled = false;
        ackBtn.dataset.alertCode = sysStatus.code || "";
        ackBtn.textContent = "Quittieren";
        ackBtn.className = "btn-secondary btn-ack";
      } else if (isMuted) {
        ackBtn.hidden = false;
        ackBtn.disabled = true;
        ackBtn.dataset.alertCode = sysStatus.code || "";
        ackBtn.textContent = "Quittiert ✓";
        ackBtn.className = "btn-secondary btn-ack is-acked";
      } else {
        ackBtn.hidden = true;
      }
    }
  }

  handleSystemAlerts(sysStatus);

  const maintPill = document.getElementById("dash-maint-pill");
  if (maintPill) {
    maintPill.className = "pill pill-warn widget-maint-pill";
    maintPill.hidden = !kpis.maintenance_overdue;
  }

  state.activeModeSlug = hk1.mode_slug || "auto";
  state.activeStatusLabel = hk1.status_label || "Normal";

  // Burner Widget & Hero Status
  const modPct = Number(t.modulation || 0);
  const powerKw = Number(t.waermeleistung_kw || 0);
  const flameActive = Number(t.flamme || 0) === 1;
  const isHeating = flameActive || modPct > 0;
  const isEco = !isHeating && (hk1.mode_slug === "eco" || hk1.mode_slug === "absenk");

  const burnerPhaseEl = document.getElementById("dash-burner-phase");
  if (burnerPhaseEl) {
    const rawBurner = String(wtc.brenner_phase_label || "Bereitschaft");
    const rawWtc = String(wtc.wtc_phase_label || "Normalbetrieb");
    let compactBurner;
    if (rawBurner.startsWith("Brenner ein:")) {
      compactBurner = `Ein · ${rawBurner.replace("Brenner ein:", "").trim()}`;
    } else if (rawBurner === "Brenner aus") {
      compactBurner = `Aus · ${rawWtc}`;
    } else {
      compactBurner = `${rawBurner.replace(/^Brenner\s+/i, "")} · ${rawWtc}`;
    }
    burnerPhaseEl.textContent = compactBurner;
    burnerPhaseEl.title = `${rawBurner} • ${rawWtc}`;
  }
  const modValEl = document.getElementById("dash-modulation-val");
  if (modValEl) {
    const modNumEl = modValEl.querySelector("[data-mod-num]");
    const modStr = t.modulation !== null && t.modulation !== undefined ? String(Math.round(modPct)) : "–";
    if (modNumEl) {
      modNumEl.textContent = modStr;
    } else {
      modValEl.textContent = `${modStr}%`;
    }
  }
  const powerEl = document.getElementById("dash-power-kw");
  // Residual register values (e.g. 0.2 kW) while the burner is off would contradict "0%".
  const shownPowerKw = isHeating ? powerKw : 0;
  if (powerEl) {
    powerEl.textContent = `${fmtDe(shownPowerKw, 1, "0,0")} / ${fmtDe(kpis.nominal_power_kw || 15.0, 0, "15")} kW`;
  }

  // Desktop Sidebar Mini-Live-Ticker
  const sbBurner = document.getElementById("sb-burner");
  if (sbBurner) {
    if (t.modulation === null || t.modulation === undefined) {
      sbBurner.textContent = "–";
    } else {
      const burnerState = isHeating ? `${Math.round(modPct)} %` : "Standby";
      sbBurner.textContent = `${burnerState} · ${fmtDe(shownPowerKw, 1, "0,0")} kW`;
    }
  }
  const sbVlrl = document.getElementById("sb-vlrl");
  if (sbVlrl) {
    sbVlrl.textContent =
      t.vorlauf_temp != null || t.ruecklauf_temp != null
        ? `${fmtDe(t.vorlauf_temp)}° / ${fmtDe(t.ruecklauf_temp)}°`
        : "–";
  }
  const sbPress = document.getElementById("sb-press");
  if (sbPress) {
    sbPress.textContent =
      t.wasserdruck_bar != null ? `${fmtDe(t.wasserdruck_bar, 2)} bar` : "–";
  }
  const modBar = document.getElementById("dash-modulation-bar");
  if (modBar) {
    modBar.style.width = modPct > 0 ? `${Math.max(4, Math.min(100, modPct))}%` : "0%";
  }
  const flueEl = document.getElementById("dash-flue-temp");
  if (flueEl) animateNumericValue(flueEl, t.abgas_temp, (v) => `${fmtDe(v)} °C`);

  // Hero Dial Flame Status & Ambient Aura
  const heroFlameIcon = document.getElementById("dash-hero-flame-icon");
  const heroFlameText = document.getElementById("dash-hero-flame-text");
  const heroCard = document.querySelector(".hero-card");
  if (heroCard) {
    heroCard.classList.toggle("is-heating", isHeating);
    heroCard.classList.toggle("is-eco", isEco);
  }
  if (heroFlameText) {
    if (isHeating) {
      heroFlameText.textContent = `heizt · ${Math.round(modPct)} %`;
      if (heroFlameIcon) {
        setSvgVisibility(heroFlameIcon, true);
        heroFlameIcon.classList.add("flame-pulse");
      }
    } else {
      const rawPhase = String(wtc.brenner_phase_label || "").trim();
      heroFlameText.textContent =
        rawPhase && rawPhase !== "Brenner aus" ? rawPhase : "Standby · Brenner aus";
      if (heroFlameIcon) {
        setSvgVisibility(heroFlameIcon, false);
        heroFlameIcon.classList.remove("flame-pulse");
      }
    }
  }

  // HK1 Dial & Mode
  if (hk1.raumsoll_aktuell !== null && hk1.raumsoll_aktuell !== undefined) {
    updateDialDisplay(hk1.raumsoll_aktuell, true);
  } else {
    syncDialGradient();
  }
  const hk1Sub = document.getElementById("dash-hk1-vorlauf-sub");
  if (hk1Sub) {
    hk1Sub.textContent = `VL ${fmtDe(hk1.vorlaufist)}° · Soll ${fmtDe(hk1.vorlaufsoll_aktuell)}°`;
  }
  const hk1Pill = document.getElementById("dash-hk1-status-pill");
  if (hk1Pill) hk1Pill.textContent = "Witterungsgeführt";

  const lblKomf = document.getElementById("lbl-mode-komfort");
  if (lblKomf) lblKomf.textContent = `${fmtDe(hk1.raumsoll_komfort)} °C`;
  const lblNorm = document.getElementById("lbl-mode-normal");
  if (lblNorm) lblNorm.textContent = `${fmtDe(hk1.raumsoll_normal)} °C`;
  const lblAbs = document.getElementById("lbl-mode-absenk");
  if (lblAbs) lblAbs.textContent = `${fmtDe(hk1.raumsoll_absenk)} °C`;

  document.querySelectorAll(".mode-btn").forEach((btn) => {
    const modeVal = btn.getAttribute("data-mode");
    const isSelected =
      modeVal === hk1.mode_slug || (modeVal === "eco" && hk1.mode_slug === "absenk");
    btn.setAttribute("aria-pressed", String(isSelected));
    btn.classList.toggle("is-active", isSelected);
  });

  // Warmwasser Card & Tank Visual
  state.wwPushActive = Boolean(ww.push_active);
  const wwIst = document.getElementById("dash-ww-ist");
  if (wwIst) animateNumericValue(wwIst, ww.ist_temp, (v) => fmtDe(v));
  const wwSoll = document.getElementById("dash-ww-soll");
  if (wwSoll) animateNumericValue(wwSoll, ww.soll_aktuell, (v) => fmtDe(v));
  const wwStatus = document.getElementById("dash-ww-status-text");
  if (wwStatus) {
    if (dhwCharging) {
      wwStatus.textContent = "Lädt";
      wwStatus.className = "widget-status tone-heat";
    } else {
      const raw = ww.status_label || "Normal";
      let clean = raw
        .replace("Standby: inaktiv", "Bereit")
        .replace("Zeitprogramm – ", "")
        .replace(" inaktiv", "")
        .replace(" aktiv", "");
      if (clean === "Warmwasserladung") clean = "Lädt";
      if (clean.endsWith(":")) clean = clean.slice(0, -1);
      wwStatus.textContent = clean || "Bereit";
      wwStatus.className = "widget-status tone-ok";
    }
  }
  const wwBar = document.getElementById("dash-ww-bar");
  if (wwBar) {
    if (
      ww.ist_temp !== null &&
      ww.ist_temp !== undefined &&
      ww.soll_aktuell !== null &&
      ww.soll_aktuell !== undefined &&
      Number(ww.soll_aktuell) > 0
    ) {
      const pct = Math.max(10, Math.min(100, (Number(ww.ist_temp) / Number(ww.soll_aktuell)) * 100));
      wwBar.style.height = `${Math.round(pct)}%`;
      wwBar.style.width = "100%";
    } else {
      wwBar.style.height = "0%";
    }
  }
  const dhwBtn = document.getElementById("dhwBoostBtn");
  const dhwLbl = document.getElementById("dhwBoostLabel");
  const dhwChev = document.getElementById("dhwBoostChev");
  if (dhwBtn && dhwLbl) {
    dhwBtn.className = state.wwPushActive ? "widget-foot-action is-active" : "widget-foot-action";
    dhwLbl.textContent = state.wwPushActive ? "WW-Push aktiv" : "1× WW-Push";
    if (dhwChev) dhwChev.textContent = state.wwPushActive ? "×" : "›";
    dhwBtn.setAttribute(
      "aria-label",
      state.wwPushActive
        ? "WW-Push aktiv – tippen zum Beenden"
        : "1× WW-Push Einmalladung starten"
    );
  }

  // Pressure Widget (pressure_guard SSOT + 5-zone gauge)
  const pressEl = document.getElementById("dash-pressure");
  const pressMarker = document.getElementById("dash-pressure-marker");
  const pressStatus = document.getElementById("dash-pressure-status");
  const pressRange = document.getElementById("dash-pressure-range");
  const pGuard = kpis.pressure_guard || data.pressure_guard || {};
  if (pressEl) animateNumericValue(pressEl, t.wasserdruck_bar, (v) => fmtDe(v, 2));

  if (
    t.wasserdruck_bar !== null &&
    t.wasserdruck_bar !== undefined &&
    Number.isFinite(Number(t.wasserdruck_bar))
  ) {
    const barVal = Math.round(Number(t.wasserdruck_bar) * 100) / 100;
    const effectiveKey = String(
      kpis.water_pressure_status || pGuard.status || "optimal"
    ).toLowerCase();

    const statusMeta = {
      critical_low: { label: "Kritisch", toneCls: "tone-crit", markerCls: "pressure-marker is-crit" },
      critical_high: { label: "Kritisch", toneCls: "tone-crit", markerCls: "pressure-marker is-crit" },
      low: { label: "Nachfüllbereich", toneCls: "tone-warn", markerCls: "pressure-marker is-warn" },
      suboptimal_low: { label: "Nachfüllbereich", toneCls: "tone-warn", markerCls: "pressure-marker is-warn" },
      warning_low: { label: "Nachfüllbereich", toneCls: "tone-warn", markerCls: "pressure-marker is-warn" },
      elevated: { label: "Erhöht", toneCls: "tone-warn", markerCls: "pressure-marker is-warn" },
      warning_high: { label: "Erhöht", toneCls: "tone-warn", markerCls: "pressure-marker is-warn" },
      high: { label: "Erhöht", toneCls: "tone-warn", markerCls: "pressure-marker is-warn" },
      switching_impulse: {
        label: "Schalt-Impuls (WW)",
        title: "3-Wege-Ventil Schalt-Impuls (WW-Umschaltung)",
        toneCls: "tone-ok",
        markerCls: "pressure-marker is-ok",
      },
      optimal: { label: "Optimal", toneCls: "tone-ok", markerCls: "pressure-marker is-ok" },
      tolerance: { label: "Toleranz (OK)", toneCls: "tone-ok", markerCls: "pressure-marker is-ok" },
      tolerance_low: { label: "Toleranz (OK)", toneCls: "tone-ok", markerCls: "pressure-marker is-ok" },
      tolerance_high: { label: "Toleranz (OK)", toneCls: "tone-ok", markerCls: "pressure-marker is-ok" },
    };
    const chosen = statusMeta[effectiveKey] || {
      label: pGuard.label || "Optimal",
      title: pGuard.title || "",
      toneCls:
        pGuard.severity === "error"
          ? "tone-crit"
          : pGuard.severity === "warning"
          ? "tone-warn"
          : "tone-ok",
      markerCls:
        pGuard.severity === "error"
          ? "pressure-marker is-crit"
          : pGuard.severity === "warning"
          ? "pressure-marker is-warn"
          : "pressure-marker is-ok",
    };

    if (pressMarker) {
      const pctPos = Math.max(4, Math.min(96, ((barVal - 0.8) / 1.7) * 100));
      pressMarker.hidden = false;
      pressMarker.style.left = `${pctPos.toFixed(1)}%`;
      pressMarker.className = chosen.markerCls;
    }

    if (pressStatus) {
      const guardStatus = String(pGuard.status || "").toLowerCase();
      const useGuardLabel =
        effectiveKey !== "switching_impulse" && guardStatus === effectiveKey && Boolean(pGuard.label);
      pressStatus.textContent = useGuardLabel ? pGuard.label : chosen.label;
      const statusTitle = chosen.title || pGuard.title || "";
      if (statusTitle) {
        pressStatus.title = statusTitle;
      } else {
        pressStatus.removeAttribute("title");
      }
      pressStatus.className = "";
      if (pressStatus.parentElement) {
        pressStatus.parentElement.className = `widget-foot-status ${chosen.toneCls}`;
      }
    }

    if (pressRange) {
      const optimalRangeText = formatDeDecimalText(
        kpis.water_pressure_optimal_range || pGuard.optimal_range || "1,50–1,85 bar"
      );
      if (
        (effectiveKey === "low" || effectiveKey === "suboptimal_low") &&
        Boolean(pGuard.p_crit_low_24h || kpis.p_crit_low_24h)
      ) {
        pressRange.textContent = "⚡ P_CRIT_LOW (24h)";
        pressRange.className = "tone-warn widget-press-range-warn";
        pressRange.title =
          `Kurzzeitiger Druckabfall (< 1,20 bar) in den letzten 24h registriert · Ziel: ${optimalRangeText}`;
      } else {
        pressRange.textContent = optimalRangeText;
        pressRange.className = "tone-muted";
        pressRange.removeAttribute("title");
      }
    }
  } else {
    if (pressMarker) pressMarker.hidden = true;
    if (pressStatus) {
      pressStatus.textContent = "–";
      pressStatus.removeAttribute("title");
      if (pressStatus.parentElement) {
        pressStatus.parentElement.className = "widget-foot-status tone-muted";
      }
    }
    if (pressRange) {
      pressRange.textContent = formatDeDecimalText(
        kpis.water_pressure_optimal_range || pGuard.optimal_range || "1,50–1,85 bar"
      );
      pressRange.className = "tone-muted";
      pressRange.removeAttribute("title");
    }
  }

  // Outdoor Widget
  const outEl = document.getElementById("dash-outdoor-temp");
  if (outEl && t.aussen_temp !== null && t.aussen_temp !== undefined) {
    animateNumericValue(
      outEl,
      t.aussen_temp,
      (v) => `${Number(v) >= 0 ? "+" : ""}${fmtDe(v)}`
    );
    state.outdoorTemp = Number(t.aussen_temp);
  }
  const hzDemand = document.getElementById("dash-hz-demand");
  if (hzDemand) hzDemand.textContent = `${fmtDe(hk1.vorlaufsoll_aktuell)} °C`;
  const sowiLabel = document.getElementById("dash-sowi-label");
  if (sowiLabel) {
    const isSummer = Number(hk1.sowi_umschaltung) === 1;
    sowiLabel.textContent = isSummer ? "Sommerbetrieb (HZ aus)" : "Heizbetrieb aktiv";
    sowiLabel.className = isSummer
      ? "widget-meta widget-status tone-muted"
      : "widget-meta widget-status tone-ok";
  }

  // Interactive 4-Node Hydraulic Schematic & Inspector (delegated to hydraulics.js)
  if (!hydInitialized) {
    initHydraulics();
    hydInitialized = true;
  }
  renderHydraulics(data);

  // Remove initial shimmer skeletons on live load
  document.querySelectorAll(".skeleton-shimmer").forEach((el) => {
    el.classList.remove("skeleton-shimmer");
  });

  // View 2: HK1 Heating Curve
  const hk1CardSub = document.getElementById("hk1-card-subtitle");
  if (hk1CardSub) {
    hk1CardSub.textContent = `Witterungsgeführte Vorlaufregelung · ${hk1.mode_label || "Automatik"}`;
  }
  const hk1CardVl = document.getElementById("hk1-card-vl");
  if (hk1CardVl) {
    hk1CardVl.textContent = `${fmtDe(hk1.vorlaufist)} / ${fmtDe(hk1.vorlaufsoll_aktuell)} °C`;
  }
  const hk1DeskVl = document.getElementById("hk1-desk-vl");
  if (hk1DeskVl) {
    hk1DeskVl.textContent = `Vorlauf Ist ${fmtDe(hk1.vorlaufist)}° / Soll ${fmtDe(hk1.vorlaufsoll_aktuell)} °C`;
  }
  const telOut = document.getElementById("telemetry-out");
  if (telOut) {
    if (
      state.outdoorTemp !== null &&
      state.outdoorTemp !== undefined &&
      !Number.isNaN(Number(state.outdoorTemp))
    ) {
      const sign = Number(state.outdoorTemp) >= 0 ? "+" : "";
      telOut.textContent = `Ta: ${sign}${fmtDe(state.outdoorTemp)} °C`;
    } else {
      telOut.textContent = "Ta: – °C";
    }
  }
  const telFlow = document.getElementById("telemetry-flow");
  if (telFlow) {
    telFlow.textContent = `Tv: ${fmtDe(hk1.vorlaufsoll_aktuell)} °C`;
  }

  // Sync curve presets from live payload (Single Source of Truth)
  for (const presetKey of ["komfort", "normal", "absenk"]) {
    const preset = state.curvePresets[presetKey];
    const vl = hk1[`vorlaufsoll_${presetKey}`];
    const rs = hk1[`raumsoll_${presetKey}`];
    const st = hk1[`steilheit_${presetKey}`];
    const vs = hk1[`verschiebung_${presetKey}`];
    if (vl != null) preset.targetFlow = Number(vl);
    if (rs != null) preset.roomTarget = Number(rs);
    if (st != null) {
      preset.steepness = Number(st);
      preset.offset = vs != null ? Number(vs) : 0.0;
    }
  }

  const effStatus = (
    (hk1.status_label || "") +
    " " +
    (hk1.active_mode_label || "")
  ).toLowerCase();
  const isActKomf = effStatus.includes("komfort");
  const isActAbs = effStatus.includes("absenk") || effStatus.includes("eco");
  const isActNorm = !isActKomf && !isActAbs;

  const activeByPreset = {
    komfort: isActKomf,
    normal: isActNorm,
    absenk: isActAbs,
  };
  for (const presetKey of ["komfort", "normal", "absenk"]) {
    const isAct = activeByPreset[presetKey];
    const dotEl = document.getElementById(`badge-curve-${presetKey}-active`);
    if (dotEl) {
      dotEl.classList.toggle("is-hidden", !isAct);
      dotEl.hidden = !isAct;
    }
    const badgeEl = document.getElementById(`badge-curve-${presetKey}-tv`);
    const targetFlow = state.curvePresets[presetKey]?.targetFlow;
    if (badgeEl && targetFlow != null) {
      badgeEl.textContent = `${fmtDe(targetFlow, 0)}°`;
    }
    const regEl = document.getElementById(`hk1-reg-${presetKey}`);
    if (regEl) {
      regEl.innerHTML = `${fmtDe(hk1[`raumsoll_${presetKey}`])}°<span class="reg-vl">VL ${fmtDe(hk1[`vorlaufsoll_${presetKey}`], 0)}°</span>`;
    }
  }

  if (!state.userHasSelectedPreset) {
    state.selectedCurvePreset = isActKomf ? "komfort" : isActAbs ? "absenk" : "normal";
    updateCurvePresetSelectionUI(state.selectedCurvePreset);
  }

  renderHeatingCurve();

  // View 3 KPIs
  const useIntegral =
    kpis.integral_total_kwh !== null &&
    kpis.integral_total_kwh !== undefined &&
    (Number(kpis.integral_total_kwh) >= 0.05 || !t.waermemenge_kwh);
  const totalKwh = useIntegral ? kpis.integral_total_kwh : t.waermemenge_kwh;
  const hzKwh =
    useIntegral && kpis.integral_hz_kwh != null
      ? kpis.integral_hz_kwh
      : t.waermemenge_heizen_kwh;
  const wwKwh =
    useIntegral && kpis.integral_ww_kwh != null
      ? kpis.integral_ww_kwh
      : t.waermemenge_ww_kwh;
  const anaDaily = document.getElementById("ana-daily-total");
  if (anaDaily) anaDaily.textContent = fmtDe(totalKwh, 1);
  const anaSplit = document.getElementById("ana-daily-split");
  if (anaSplit) {
    const hzRound =
      hzKwh !== null && hzKwh !== undefined && !Number.isNaN(Number(hzKwh))
        ? Math.round(Number(hzKwh))
        : "–";
    const wwRound =
      wwKwh !== null && wwKwh !== undefined && !Number.isNaN(Number(wwKwh))
        ? Math.round(Number(wwKwh))
        : "–";
    anaSplit.textContent = `HZ ${hzRound} · WW ${wwRound}`;
    anaSplit.title = `Heizen: ${fmtDe(hzKwh, 1)} kWh · Warmwasser: ${fmtDe(wwKwh, 1)} kWh`;
  }
  const wemBadge = document.getElementById("ana-daily-wem-badge");
  if (wemBadge) {
    const deltaPct = Number(kpis.wem_delta_pct || 0);
    const isDivergent = Boolean(kpis.wem_divergence) || Math.abs(deltaPct) > 15;
    if (isDivergent && kpis.wem_delta_pct !== null && kpis.wem_delta_pct !== undefined) {
      wemBadge.classList.remove("is-hidden");
      wemBadge.hidden = false;
      wemBadge.textContent = `Δ ${deltaPct > 0 ? "+" : ""}${Math.round(deltaPct)} %`;
      wemBadge.title = `WEM-Zähler weicht um ${fmtDe(deltaPct, 1)} % vom physikalischen VPT-Integral ab`;
    } else {
      wemBadge.classList.add("is-hidden");
      wemBadge.hidden = true;
      wemBadge.removeAttribute("title");
    }
  }
  const condScoreEl = document.getElementById("ana-condensing-score");
  const condSubEl = document.getElementById("ana-condensing-sub");
  const c50 = kpis.condensing_50_pct;
  const c55 = kpis.condensing_55_pct;
  const avgRl = kpis.avg_hz_ruecklauf_temp ?? t.ruecklauf_temp;
  if (condScoreEl) {
    condScoreEl.textContent =
      c50 !== null && c50 !== undefined
        ? `${fmtDe(c50, 1)} % (< 50 °C)`
        : "– % (< 50 °C)";
  }
  if (condSubEl) {
    const c55Str = c55 !== null && c55 !== undefined ? `${fmtDe(c55, 1)} %` : "–";
    const rlStr = avgRl !== null && avgRl !== undefined ? `${fmtDe(avgRl, 1)} °C` : "–";
    condSubEl.textContent = `Taupunkt < 55 °C: ${c55Str} · Ø RL ${rlStr}`;
  }
  const anaStarts = document.getElementById("ana-starts-total");
  if (anaStarts) anaStarts.textContent = t.starts ?? "–";
  const anaStarts24 = document.getElementById("ana-starts-24h");
  if (anaStarts24) anaStarts24.textContent = `+${kpis.starts_24h || 0} (24h)`;
  const anaHours = document.getElementById("ana-hours-total");
  if (anaHours) anaHours.textContent = fmtDe(t.betriebsstunden, 0, "–");
  const avgEl = document.getElementById("ana-avg-cycle");
  if (avgEl) {
    if (t.starts && t.betriebsstunden) {
      const avgMin = (Number(t.betriebsstunden) * 60) / Number(t.starts);
      avgEl.textContent = `Ø ${fmtDe(avgMin, 1)} min/Start`;
      avgEl.title = `Durchschnittliche Laufzeit: ${fmtDe(avgMin, 1)} Minuten pro Brennerstart`;
    } else {
      avgEl.textContent = "Ø – min/Start";
      avgEl.removeAttribute("title");
    }
  }
}

export async function fetchLive() {
  try {
    const resp = await fetch("/api/live", { headers: getAuthHeaders(false) });
    if (!resp.ok) {
      setHeaderOffline(`HTTP ${resp.status}`);
      return false;
    }
    const data = await resp.json();
    applyLivePayload(data);
    return true;
  } catch (err) {
    console.error("Failed to fetch /api/live:", err);
    setHeaderOffline("Offline");
    return false;
  }
}

export async function fetchDiagnostics() {
  try {
    const resp = await fetch("/api/diagnostics", { headers: getAuthHeaders(false) });
    if (!resp.ok) return;
    const d = await resp.json();

    const overallBadge = document.getElementById("diag-overall-badge");
    const bus = d.bus || {};
    const fault = d.fault || {};
    const db = d.db || {};
    const lat = d.latest || {};

    const remH =
      lat.wtc_zeit_bis_wartung !== undefined && lat.wtc_zeit_bis_wartung !== null
        ? Number(lat.wtc_zeit_bis_wartung)
        : null;
    const intH =
      lat.wtc_wartungsintervall !== undefined && lat.wtc_wartungsintervall !== null
        ? Number(lat.wtc_wartungsintervall)
        : 3500;
    const isMaintOverdue =
      (remH !== null && remH <= 0) ||
      (fault.message_type === "Info" && fault.raw_code === 1) ||
      (fault.message_type === "Warnung" && fault.raw_code === 1);

    const sysStatus = d.system_status || {};
    const hasFault = Number(fault.active_fault_code || 0) > 0 || fault.severity === "error";
    const hasBusError = Boolean(bus.last_error) || Number(bus.consecutive_failures || 0) > 0;
    const isDbDegraded = db.db_ok === false;
    const isErrorState = sysStatus.severity === "error" || hasBusError || isDbDegraded;
    const isWarningState = !isErrorState && sysStatus.severity === "warning";

    if (overallBadge) {
      if (isErrorState) {
        const rawCode = Number(fault.active_fault_code);
        const errTitle = isDbDegraded
          ? "SQLite WAL degraded"
          : sysStatus.title
          ? escapeHtml(sysStatus.title)
          : Number.isFinite(rawCode) && rawCode > 0
          ? `Störung F${rawCode}`
          : "Störung aktiv";
        overallBadge.className = "pill pill-crit";
        overallBadge.innerHTML = `<span class="live-dot is-error" aria-hidden="true"></span> ${errTitle}`;
      } else if (isWarningState) {
        const rawWarnCode = Number(fault.raw_code);
        const warnTitle =
          sysStatus.code === "W1" || isMaintOverdue
            ? "W1 Wartung fällig"
            : sysStatus.code
            ? escapeHtml(sysStatus.code)
            : Number.isFinite(rawWarnCode) && rawWarnCode > 0
            ? `Hinweis W${rawWarnCode}`
            : "Wartung fällig";
        overallBadge.className = "pill pill-warn";
        overallBadge.innerHTML = `<span class="live-dot is-warning" aria-hidden="true"></span> ${warnTitle}`;
      } else {
        overallBadge.className = "pill pill-ok";
        overallBadge.innerHTML =
          '<span class="live-dot is-online" aria-hidden="true"></span> CAPI Bus &amp; WAL Nominal';
      }
    }

    const latEl = document.getElementById("diag-latency");
    if (latEl) latEl.textContent = `${bus.last_latency_ms || 0} ms`;
    const dbEl = document.getElementById("diag-db-rows");
    if (dbEl) dbEl.textContent = `${Number(db.telemetry_rows || 0).toLocaleString("de-DE")} Z.`;

    const faultEl = document.getElementById("diag-fault-text");
    const faultDescEl = document.getElementById("diag-fault-desc");
    const faultDotEl = document.getElementById("diag-fault-dot");
    const faultModEl = document.getElementById("diag-fault-module");

    if (faultEl) {
      if (hasFault || sysStatus.severity === "error") {
        faultEl.textContent = fault.active_fault_code
          ? `Fehler ${fault.active_fault_code}`
          : sysStatus.code || "Störung";
        faultEl.className = "inset-row-val diag-mono tone-crit";
        if (faultDescEl)
          faultDescEl.textContent =
            fault.description || sysStatus.hint || "Kessel-Störung aktiv";
        if (faultDotEl) faultDotEl.className = "live-dot is-error";
        if (faultModEl)
          faultModEl.textContent =
            fault.module_name || sysStatus.source_module || "Feuerungsmanager";
      } else if (isWarningState) {
        faultEl.textContent =
          sysStatus.code === "W1" || isMaintOverdue
            ? "W1 Fällig"
            : sysStatus.code || `Hinweis ${fault.raw_code || "W"}`;
        faultEl.className = "inset-row-val diag-mono tone-warn";
        if (faultDescEl) {
          if (fault.raw_code > 0) {
            faultDescEl.textContent =
              fault.description || `${fault.message_type} ${fault.raw_code}`;
          } else if (isMaintOverdue) {
            faultDescEl.textContent = "W1: Wartungsintervall (3.500 h) erreicht";
          } else {
            faultDescEl.textContent = sysStatus.hint || fault.description || "Hinweis aktiv";
          }
        }
        if (faultDotEl) faultDotEl.className = "live-dot is-warning";
        if (faultModEl) faultModEl.textContent = fault.module_name || "WTC";
      } else {
        faultEl.textContent = "Nominal (0)";
        faultEl.className = "inset-row-val diag-mono tone-ok";
        if (faultDescEl)
          faultDescEl.textContent = "Keine aktiven Störungen im CAN-Fehlerblock.";
        if (faultDotEl) faultDotEl.className = "live-dot is-online";
        if (faultModEl) faultModEl.textContent = "System";
      }
    }

    const pwrEl = document.getElementById("diag-power-kw");
    if (pwrEl) pwrEl.textContent = `${fmtDe(lat.waermeleistung_kw, 2, "0,00")} kW`;
    const fanEl = document.getElementById("diag-fan-rpm");
    if (fanEl) fanEl.textContent = `${lat.geblaese_rpm || 0} RPM`;
    const flowEl = document.getElementById("diag-flow-lh");
    if (flowEl) flowEl.textContent = `${fmtDe(lat.volumenstrom_lh, 0, "–")} l/h`;

    const maintEl = document.getElementById("diag-maint-h");
    const maintSub = document.getElementById("diag-maint-sub");
    if (maintEl) {
      if (isMaintOverdue) {
        maintEl.textContent = "Fällig";
        maintEl.className = "inset-row-val tone-warn";
      } else if (remH !== null && remH <= 200) {
        maintEl.textContent = `${Math.round(remH)} h (Bald)`;
        maintEl.className = "inset-row-val tone-warn";
      } else if (remH !== null) {
        maintEl.textContent = `${Math.round(remH)} h`;
        maintEl.className = "inset-row-val tone-ok";
      } else {
        maintEl.textContent = "– h";
        maintEl.className = "inset-row-val tone-muted";
      }
    }
    if (maintSub) {
      maintSub.textContent = isMaintOverdue
        ? `0 h verbleibend (${Math.round(intH)} h)`
        : `${Math.round(remH || 0)} h verbleibend (${Math.round(intH)} h)`;
    }

    const plant = d.plant_info;
    if (plant && typeof plant === "object") {
      const modelEl = document.getElementById("diag-plant-model");
      if (modelEl && plant.model) modelEl.textContent = plant.model;

      const serialEl = document.getElementById("diag-plant-serial");
      if (serialEl && plant.serial_number) {
        serialEl.textContent = plant.manufacture_year
          ? `${plant.serial_number} • Baujahr ${plant.manufacture_year}`
          : String(plant.serial_number);
      }

      const topoEl = document.getElementById("diag-plant-topology");
      if (topoEl && plant.topology) topoEl.textContent = plant.topology;

      const maint = plant.last_maintenance || {};
      const maintDateEl = document.getElementById("diag-plant-maint-date");
      if (maintDateEl && maint.date) {
        maintDateEl.textContent =
          maint.operating_hours && maint.starts
            ? `${maint.date} bei ${maint.operating_hours} / ${maint.starts}`
            : String(maint.date);
      }

      const maintWorkEl = document.getElementById("diag-plant-maint-work");
      if (maintWorkEl && maint.work_performed) {
        maintWorkEl.textContent = maint.kit_article
          ? `Wartungsset ${maint.kit_article}: ${maint.work_performed}.`
          : `${maint.work_performed}.`;
      }

      const proto = plant.maintenance_protocol || {};
      const protoDateEl = document.getElementById("diag-plant-protocol-date");
      if (protoDateEl && proto.date) {
        protoDateEl.textContent = `W1-Wartungsprotokoll vom ${proto.date}`;
      }

      const wq = proto.water_quality || {};
      const waterEl = document.getElementById("diag-plant-water");
      if (waterEl && wq.after) {
        waterEl.textContent =
          wq.before && wq.status
            ? `${wq.after} (Aufbereitet über VE-Patrone von ${wq.before}; ${wq.status})`
            : wq.summary || String(wq.after);
      }

      const gas = proto.gas_pressure || {};
      const gasEl = document.getElementById("diag-plant-gas");
      if (gasEl && (gas.summary || gas.value)) {
        gasEl.textContent = gas.summary || String(gas.value);
      }

      const anode = proto.anode_test || {};
      const anodeEl = document.getElementById("diag-plant-anode");
      if (anodeEl && (anode.summary || anode.value)) {
        anodeEl.textContent = anode.summary || String(anode.value);
      }
    }

    const auditWrap = document.getElementById("diag-audit-list");
    const logs = d.audit_logs || [];
    if (auditWrap) {
      if (logs.length === 0) {
        auditWrap.innerHTML =
          '<div class="inset-row-empty">Noch keine Schreibbefehle protokolliert.</div>';
      } else {
        // Collapse consecutive identical entries ("5× rejected_pin") so repeats don't flood the list.
        const grouped = [];
        for (const item of logs.slice(0, 30)) {
          const prev = grouped[grouped.length - 1];
          if (
            prev &&
            prev.item.action === item.action &&
            prev.item.param_key === item.param_key &&
            prev.item.status === item.status &&
            prev.item.actor === item.actor
          ) {
            prev.count += 1;
          } else {
            grouped.push({ item, count: 1 });
          }
        }
        const expanded = auditWrap.dataset.expanded === "1";
        auditWrap.innerHTML = grouped
          .map(({ item, count }, idx) => {
            const extraCls =
              idx >= 5 && !expanded ? " is-hidden audit-extra" : idx >= 5 ? " audit-extra" : "";
            const extraAttr = idx >= 5 && !expanded ? " hidden" : "";
            const dt = escapeHtml(new Date(item.timestamp * 1000).toLocaleTimeString("de-DE"));
            const ok = item.status === "ok";
            const badgeCls = ok ? "pill-ok" : "pill-crit";
            const countTag =
              count > 1
                ? ` <span class="pill pill-neutral audit-count-pill">×${count}</span>`
                : "";
            return `
              <div class="inset-row audit-row${extraCls}"${extraAttr}>
                <div class="audit-row-main">
                  <div class="audit-group-head">
                    <span class="audit-action">${escapeHtml(item.action)} (${escapeHtml(item.param_key)})</span>${countTag}
                  </div>
                  <span class="audit-meta">${dt} • ${escapeHtml(item.actor)} • Soll: ${escapeHtml(item.requested_value)} → Ist: ${escapeHtml(item.verified_value ?? "-")}</span>
                </div>
                <span class="pill ${badgeCls} audit-status-pill">${escapeHtml(item.status)} (${Number(item.latency_ms) || 0}ms)</span>
              </div>
            `;
          })
          .join("");
        if (grouped.length > 5) {
          auditWrap.insertAdjacentHTML(
            "beforeend",
            `<button type="button" id="btn-audit-toggle" class="audit-toggle-btn" aria-expanded="${expanded ? "true" : "false"}">${expanded ? "Weniger anzeigen" : `Mehr anzeigen (${grouped.length - 5})`}</button>`
          );
        }
        if (!auditWrap.dataset.bound) {
          auditWrap.dataset.bound = "1";
          auditWrap.addEventListener("click", (ev) => {
            const btn = ev.target.closest("#btn-audit-toggle");
            if (!btn) return;
            const open = auditWrap.dataset.expanded !== "1";
            auditWrap.dataset.expanded = open ? "1" : "0";
            const extras = auditWrap.querySelectorAll(".audit-extra");
            extras.forEach((el) => {
              el.hidden = !open;
              el.classList.toggle("is-hidden", !open);
            });
            btn.setAttribute("aria-expanded", String(open));
            btn.textContent = open ? "Weniger anzeigen" : `Mehr anzeigen (${extras.length})`;
          });
        }
      }
    }

    const alertStatus = d.alert_status || {};
    const recentEventsEl = document.getElementById("push-recent-events");
    if (recentEventsEl) {
      const autoCleared = alertStatus.recent_auto_cleared || [];
      if (autoCleared.length === 0) {
        recentEventsEl.innerHTML =
          '<div class="inset-row-empty">Keine transienten Glitches protokolliert (Kessel läuft stabil).</div>';
      } else {
        recentEventsEl.innerHTML = autoCleared
          .slice(-5)
          .reverse()
          .map((ev) => {
            const timeStr = escapeHtml(new Date(ev.cleared_at * 1000).toLocaleTimeString("de-DE"));
            return `<div class="inset-row">
              <span class="inset-row-key"><span>✓ <strong>${escapeHtml(ev.code)}</strong></span><small>von Kessel nach ${Number(ev.duration_seconds)}s quittiert</small></span>
              <span class="inset-row-val diag-mono">${timeStr}</span>
            </div>`;
          })
          .join("");
      }
    }
    renderSystemEvents(d.system_events || []);
    updatePushStatusUI();
  } catch (err) {
    console.error("Failed to fetch diagnostics:", err);
  }
}

const EVENT_TYPE_LABELS = {
  maintenance: { label: "Wartung (W1)", cls: "pill-warn" },
  refill: { label: "Nachfüllung / MAG", cls: "pill-accent" },
  inspection: { label: "Prüfung / Messung", cls: "pill-ok" },
  note: { label: "Anlagen-Notiz", cls: "pill-neutral" },
};

export function renderSystemEvents(events) {
  const wrap = document.getElementById("diag-events-list");
  if (!wrap) return;
  const list = Array.isArray(events) ? events : [];
  if (list.length === 0) {
    wrap.innerHTML =
      '<div class="inset-row-empty">Noch keine Wartungs- oder Anlagen-Events protokolliert.</div>';
    return;
  }
  wrap.innerHTML = list
    .slice(0, 20)
    .map((ev) => {
      const meta = EVENT_TYPE_LABELS[ev.event_type] || EVENT_TYPE_LABELS.note;
      const dt = escapeHtml(
        new Date((Number(ev.timestamp) || 0) * 1000).toLocaleString("de-DE", {
          day: "2-digit",
          month: "2-digit",
          year: "numeric",
          hour: "2-digit",
          minute: "2-digit",
        })
      );
      const waterPart = ev.water_meta
        ? ` · <span class="event-water-meta">${escapeHtml(ev.water_meta)}</span>`
        : "";
      const snap = `${fmtDe(ev.pressure_bar, 2)} bar · ${Math.round(Number(ev.fan_rpm || 0))} RPM · ${fmtDe(ev.operating_hours, 0)} h`;
      return `
        <div class="inset-row-stack event-row">
          <div class="event-row-head">
            <span class="pill ${meta.cls}">${escapeHtml(meta.label)}</span>
            <span class="event-row-date">${dt}</span>
          </div>
          <p class="event-row-note">${escapeHtml(ev.note)}</p>
          <span class="event-row-snap">Snapshot: ${escapeHtml(snap)}${waterPart}</span>
        </div>
      `;
    })
    .join("");
}

export function initSystemEventForm() {
  const toggleBtn = document.getElementById("btn-toggle-event-form");
  const cancelBtn = document.getElementById("btn-cancel-event");
  const form = document.getElementById("diag-event-form");
  if (!toggleBtn || !form) return;

  const setFormOpen = (open) => {
    form.hidden = !open;
    form.classList.toggle("is-hidden", !open);
    toggleBtn.setAttribute("aria-expanded", String(open));
  };

  toggleBtn.addEventListener("click", () => {
    const isHidden = form.hidden || form.classList.contains("is-hidden");
    setFormOpen(isHidden);
    if (isHidden) {
      const noteInput = document.getElementById("event-note-input");
      if (noteInput) noteInput.focus();
    }
  });

  if (cancelBtn) {
    cancelBtn.addEventListener("click", () => {
      form.reset();
      setFormOpen(false);
    });
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const typeEl = document.getElementById("event-type-select");
    const noteEl = document.getElementById("event-note-input");
    const waterEl = document.getElementById("event-water-input");
    const note = (noteEl ? noteEl.value : "").trim();
    if (!note) return;

    const payload = {
      event_type: typeEl ? typeEl.value : "note",
      note,
      water_meta: (waterEl ? waterEl.value : "").trim(),
    };

    try {
      const resp = await fetch("/api/events", {
        method: "POST",
        headers: getAuthHeaders(false, true),
        body: JSON.stringify(payload),
      });
      const respData = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        showToast(respData.error || "Event konnte nicht gespeichert werden", true);
        return;
      }
      form.reset();
      setFormOpen(false);
      if (respData.system_events) {
        renderSystemEvents(respData.system_events);
      } else {
        await fetchDiagnostics();
      }
      showToast("Anlagen-Event protokolliert", false);
    } catch (err) {
      console.error("Failed to save system event:", err);
      showToast("Netzwerkfehler beim Speichern des Events", true);
    }
  });
}

// HK1 Operating Mode Confirmation
const MODE_LABELS = { auto: "Auto", komfort: "Komfort", normal: "Normal", eco: "Absenk" };

function buildModeConfirmText(current, target) {
  const label = MODE_LABELS[target] || target;
  if (target === "auto") {
    return {
      title: "Zurück auf Auto?",
      text: "Das Zeitprogramm 1 wird wieder aktiviert. Die Heizung wechselt dann automatisch zwischen Komfort, Normal und Nachtabsenkung.",
      ok: "Auto aktivieren",
    };
  }
  if (current === "auto") {
    return {
      title: `Dauerhaft ${label}?`,
      text: `Das automatische Zeitprogramm (Nachtabsenkung / Abend-Komfort) wird dauerhaft deaktiviert. Die Heizung bleibt auf ${label}, bis du wieder auf Auto zurückstellst.`,
      ok: `${label} aktivieren`,
    };
  }
  return {
    title: `Auf ${label} umschalten?`,
    text: `Die Heizung bleibt dauerhaft auf ${label}. Das Zeitprogramm bleibt deaktiviert, bis du wieder auf Auto zurückstellst.`,
    ok: `${label} aktivieren`,
  };
}

export function requestModeChange(target) {
  const current = state.activeModeSlug || "auto";
  if (
    target === current ||
    (target === "eco" && current === "absenk") ||
    (target === "absenk" && current === "eco")
  ) {
    return; // already active: no API request
  }
  const copy = buildModeConfirmText(current, target);
  openConfirmDialog({
    title: copy.title,
    text: copy.text,
    okLabel: copy.ok,
    destructive: false,
    onConfirm: () => sendControl("mode", target),
  });
}

export function requestDhwPushToggle() {
  if (!state.wwPushActive) {
    openConfirmDialog({
      title: "Warmwasser-Einmalladung starten?",
      text: "Der Speicher wird einmalig außerhalb des Zeitprogramms auf Solltemperatur geladen. Während der Ladung schaltet die hydraulische Weiche regulär in den Bypass-Modus.",
      okLabel: "Einmalladung starten",
      destructive: false,
      onConfirm: () => sendControl("dhw_push", true),
    });
  } else {
    openConfirmDialog({
      title: "Warmwasser-Einmalladung beenden?",
      text: "Die laufende 1× WW-Push-Ladung wird abgebrochen und die Anlage kehrt in das reguläre Zeitprogramm zurück.",
      okLabel: "Einmalladung beenden",
      destructive: true,
      onConfirm: () => sendControl("dhw_push", false),
    });
  }
}

export async function sendControl(action, value, preset) {
  if (action === "mode") {
    document.querySelectorAll(".mode-btn").forEach((btn) => {
      const modeVal = btn.getAttribute("data-mode");
      const isTarget =
        modeVal === String(value) ||
        (modeVal === "eco" && String(value) === "absenk");
      btn.setAttribute("aria-pressed", String(isTarget));
      btn.classList.toggle("is-active", isTarget);
    });
  }

  try {
    const resp = await fetch("/api/control", {
      method: "POST",
      headers: getAuthHeaders(true, true),
      body: JSON.stringify({ action, value, preset: preset || "normal" }),
    });
    const data = await resp.json();
    if (resp.status === 403) {
      state.pinVerifiedLan = false;
      await fetchLive();
      openAdminDialog(() => sendControl(action, value, preset));
      return;
    }
    if (!resp.ok) {
      await fetchLive();
      showToast(data.error || "Einstellung konnte nicht übernommen werden", true);
      return;
    }
    if (data.live) {
      applyLivePayload(data.live);
    } else {
      await fetchLive();
    }
    showToast(data.message || "Einstellung wurde von der Heizung übernommen", false);
    if (state.activeTab === "diagnostics") {
      await fetchDiagnostics();
    }
  } catch (err) {
    await fetchLive();
    showToast("Verbindungsfehler zur Heizung", true);
  }
}
