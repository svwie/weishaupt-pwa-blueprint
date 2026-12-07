/* Interactive 4-node hydraulic schematic, DHW bypass SSOT, and inline inspector. */

import { escapeHtml, fmtDe, state } from "./state.js?v=37";

const HYD_NODE_ORDER = ["kessel", "weiche", "hk1", "ww"];

const PRESET_LABELS = {
  komfort: "Komfort",
  normal: "Normal",
  absenk: "Absenk",
};

const ALLOWED_PILL_CLASSES = new Set([
  "pill pill-ok",
  "pill pill-warn",
  "pill pill-crit",
  "pill pill-heat",
  "pill pill-water",
  "pill pill-neutral",
  "pill pill-accent",
]);

const PRESSURE_STATUS_META = {
  critical_low: { label: "Kritisch", pillClass: "pill pill-crit" },
  critical_high: { label: "Kritisch", pillClass: "pill pill-crit" },
  low: { label: "Nachfüllbereich", pillClass: "pill pill-warn" },
  suboptimal_low: { label: "Nachfüllbereich", pillClass: "pill pill-warn" },
  warning_low: { label: "Nachfüllbereich", pillClass: "pill pill-warn" },
  warning_high: { label: "Erhöht", pillClass: "pill pill-warn" },
  elevated: { label: "Erhöht", pillClass: "pill pill-warn" },
  high: { label: "Erhöht", pillClass: "pill pill-warn" },
  switching_impulse: { label: "Schalt-Impuls (WW)", pillClass: "pill pill-ok" },
  optimal: { label: "Optimal", pillClass: "pill pill-ok" },
  tolerance: { label: "Toleranz (OK)", pillClass: "pill pill-ok" },
  tolerance_low: { label: "Toleranz (OK)", pillClass: "pill pill-ok" },
  tolerance_high: { label: "Toleranz (OK)", pillClass: "pill pill-ok" },
  unknown: { label: "Unbekannt", pillClass: "pill pill-neutral" },
};

const _boundHydNodes = new WeakSet();
let lastLiveData = null;

function toFiniteNumber(val) {
  if (
    val === null ||
    val === undefined ||
    val === "" ||
    (typeof val === "string" && val.trim() === "") ||
    typeof val === "boolean"
  ) {
    return null;
  }
  const num = Number(val);
  return Number.isFinite(num) ? num : null;
}

function setText(id, text) {
  const el = document.getElementById(id);
  if (el) el.textContent = text;
}

function setSvgAttr(el, name, value) {
  if (!el) return;
  if (value === null || value === undefined) {
    el.removeAttribute(name);
  } else {
    el.setAttribute(name, String(value));
  }
}

function formatDeDecimalText(rawText) {
  return String(rawText).replace(/(\d)\.(\d)/g, "$1,$2");
}

function cleanWwStatusLabel(rawLabel) {
  const raw = String(rawLabel || "").trim();
  if (!raw) return "Bereit";
  let clean = raw
    .replace("Standby: inaktiv", "Bereit")
    .replace("Zeitprogramm – ", "")
    .replace(" inaktiv", "")
    .replace(" aktiv", "");
  if (clean === "Warmwasserladung") clean = "Lädt";
  if (clean.endsWith(":")) clean = clean.slice(0, -1);
  return clean || "Bereit";
}

function isBurnerActive(telemetry) {
  const modVal = toFiniteNumber(telemetry.modulation);
  const flameVal = toFiniteNumber(telemetry.flamme);
  return (flameVal !== null && flameVal === 1) || (modVal !== null && modVal > 0);
}

function getSelectedNode() {
  return HYD_NODE_ORDER.includes(state.hydSelectedNode) ? state.hydSelectedNode : "kessel";
}

function syncNodeSelectionUI(selectedId) {
  document.querySelectorAll("[data-hyd-node]").forEach((node) => {
    const isSelected = node.getAttribute("data-hyd-node") === selectedId;
    node.classList.toggle("is-active", isSelected);
    node.classList.toggle("is-selected", isSelected);
    node.setAttribute("aria-pressed", String(isSelected));
  });
}

function selectHydNode(nodeId, moveFocus = false) {
  if (!HYD_NODE_ORDER.includes(nodeId)) return;
  state.hydSelectedNode = nodeId;
  syncNodeSelectionUI(nodeId);
  renderHydraulicsInspector(lastLiveData || {});
  if (moveFocus) {
    const target = document.querySelector(`[data-hyd-node="${nodeId}"]`);
    if (target && typeof target.focus === "function") {
      target.focus();
    }
  }
}

/**
 * Determine whether Domestic Hot Water (WW) charging / hydraulic bypass is active.
 * Shared Single Source of Truth across badge, schematic pipes, and node inspector.
 */
export function isDhwCharging(data) {
  if (!data || typeof data !== "object") return false;
  const kpis = data.kpis || {};
  const ww = data.ww || {};
  return Boolean(
    kpis.dhw_charging_active ||
      kpis.weiche_status === "dhw_bypass" ||
      Number(ww.status_code) === 3 ||
      ww.pump_active
  );
}

/**
 * Resolve active HK1 heating curve preset ("komfort" | "normal" | "absenk"),
 * German display label, and effective steepness from `/api/live` hk1 payload.
 */
export function resolveActiveHk1Preset(hk1) {
  const safeHk1 = hk1 && typeof hk1 === "object" ? hk1 : {};
  const modeSlug = String(safeHk1.mode_slug || "").toLowerCase();

  let preset = "normal";
  if (modeSlug === "komfort") {
    preset = "komfort";
  } else if (modeSlug === "eco" || modeSlug === "absenk") {
    preset = "absenk";
  } else if (modeSlug === "normal") {
    preset = "normal";
  } else {
    const effStatus = `${safeHk1.status_label || ""} ${safeHk1.active_mode_label || ""}`.toLowerCase();
    if (effStatus.includes("komfort")) {
      preset = "komfort";
    } else if (effStatus.includes("absenk") || effStatus.includes("eco")) {
      preset = "absenk";
    }
  }

  const label = PRESET_LABELS[preset] || "Normal";
  const rawSteepness =
    safeHk1[`steilheit_${preset}`] ??
    state.curvePresets?.[preset]?.steepness ??
    safeHk1.steilheit;
  const steepness = toFiniteNumber(rawSteepness);

  return { preset, label, steepness };
}

function resolvePressurePill(pGuard, kpis) {
  const statusKey = String(pGuard.status || kpis.water_pressure_status || "").toLowerCase();
  if (statusKey === "switching_impulse") {
    return { label: "Schalt-Impuls (WW)", pillClass: "pill pill-ok" };
  }
  const meta = PRESSURE_STATUS_META[statusKey];
  if (meta) {
    return {
      label: pGuard.label ? String(pGuard.label) : meta.label,
      pillClass: meta.pillClass,
    };
  }
  if (pGuard.severity === "error") {
    return { label: pGuard.label ? String(pGuard.label) : "Kritisch", pillClass: "pill pill-crit" };
  }
  if (pGuard.severity === "warning") {
    return { label: pGuard.label ? String(pGuard.label) : "Hinweis", pillClass: "pill pill-warn" };
  }
  return {
    label: pGuard.label ? String(pGuard.label) : "–",
    pillClass: pGuard.label ? "pill pill-ok" : "pill pill-neutral",
  };
}

function buildKesselInspector({ t, kpis, wtc, dhwCharging, flameActive }) {
  const fanRpm = toFiniteNumber(t.geblaese_rpm);
  const flowLh = toFiniteNumber(t.volumenstrom_lh);
  const spreadK = toFiniteNumber(kpis.spread_k);
  const dewMargin = toFiniteNumber(kpis.dew_point_margin_k);
  const dewReserve =
    dewMargin === null ? "–" : dewMargin >= 0 ? `+${fmtDe(dewMargin)} K` : "Über Taupunkt";

  return {
    title: "WTC-GW 15-B Kessel",
    pill: dhwCharging ? "WW-Ladung" : String(wtc.brenner_phase_label || "Bereitschaft"),
    pillClass: dhwCharging ? "pill pill-water" : flameActive ? "pill pill-heat" : "pill pill-neutral",
    kvs: [
      ["Gebläse", fanRpm !== null ? `${Math.round(fanRpm).toLocaleString("de-DE")} RPM` : "–"],
      ["Volumenstrom", flowLh !== null ? `${Math.round(flowLh)} l/h` : "–"],
      ["Spreizung ΔT", spreadK !== null ? `${fmtDe(spreadK)} K` : "–"],
      ["Taupunkt-Reserve", dewReserve],
    ],
  };
}

function buildWeicheInspector({ safeData, t, kpis, dhwCharging }) {
  const pGuard = kpis.pressure_guard || safeData.pressure_guard || {};
  const pressPill = resolvePressurePill(pGuard, kpis);
  const deltaWeiche = toFiniteNumber(kpis.delta_weiche_k);
  const weicheFallback =
    deltaWeiche !== null ? `${deltaWeiche >= 0 ? "+" : ""}${fmtDe(deltaWeiche)} K` : "–";
  const weicheValue = dhwCharging
    ? "Bypass (WW)"
    : kpis.weiche_label
    ? formatDeDecimalText(kpis.weiche_label)
    : weicheFallback;
  const pumpPct = toFiniteNumber(t.pumpe_leistung);
  const pressureBar = toFiniteNumber(t.wasserdruck_bar);
  const rawOptRange = pGuard.optimal_range || kpis.water_pressure_optimal_range;

  return {
    title: "Hydraulische Weiche & Druck",
    pill: dhwCharging ? "WW-Bypass" : pressPill.label,
    pillClass: dhwCharging ? "pill pill-water" : pressPill.pillClass,
    kvs: [
      ["Weichen-ΔT", weicheValue],
      ["Umwälzpumpe", pumpPct !== null ? `${Math.round(pumpPct)} %` : "–"],
      ["Anlagendruck", pressureBar !== null ? `${fmtDe(pressureBar, 2)} bar` : "–"],
      ["Sollbereich", rawOptRange ? formatDeDecimalText(rawOptRange) : "–"],
    ],
  };
}

function buildHk1Inspector({ t, hk1, dhwCharging }) {
  const isSummer = Number(hk1.sowi_umschaltung) === 1;
  const hk1Vl = toFiniteNumber(hk1.vorlaufist ?? t.hk1_vorlauf_temp);
  const hk1Soll = toFiniteNumber(hk1.vorlaufsoll_aktuell ?? t.hk1_vorlauf_soll);
  const roomSoll = toFiniteNumber(hk1.raumsoll_aktuell ?? t.hk1_raum_soll);
  const presetInfo = resolveActiveHk1Preset(hk1);

  const modeLabelBase = hk1.mode_label ? String(hk1.mode_label) : "";
  let modeDisplay = modeLabelBase || "–";
  if (String(hk1.mode_slug || "").toLowerCase() === "auto") {
    modeDisplay = modeLabelBase
      ? modeLabelBase.toLowerCase().includes(presetInfo.label.toLowerCase())
        ? modeLabelBase
        : `${modeLabelBase} (${presetInfo.label})`
      : `Auto (${presetInfo.label})`;
  }

  const flowPair =
    hk1Vl !== null || hk1Soll !== null
      ? `${hk1Vl !== null ? `${fmtDe(hk1Vl)}°` : "–"} / ${hk1Soll !== null ? `${fmtDe(hk1Soll)}°` : "–"}`
      : "–";

  const curveDisplay =
    presetInfo.steepness !== null
      ? `Steilheit ${fmtDe(presetInfo.steepness, 2)} (${presetInfo.label})`
      : "–";

  return {
    title: "Heizkreis 1 (Heizkörper)",
    pill: dhwCharging
      ? "WW-Vorrang (Pause)"
      : isSummer
      ? "Sommerbetrieb (HZ aus)"
      : "Heizbetrieb aktiv",
    pillClass: dhwCharging ? "pill pill-water" : isSummer ? "pill pill-neutral" : "pill pill-ok",
    kvs: [
      ["Vorlauf Ist / Soll", flowPair],
      ["Raum-Soll", roomSoll !== null ? `${fmtDe(roomSoll)} °C` : "–"],
      ["Betriebsart", modeDisplay],
      ["Heizkurve", curveDisplay],
    ],
  };
}

function buildWwInspector({ ww, dhwCharging }) {
  const wwPushActive = Boolean(ww.push_active ?? state.wwPushActive);
  const wwIst = toFiniteNumber(ww.ist_temp);
  const wwSoll = toFiniteNumber(ww.soll_aktuell);
  const wwStoragePair =
    wwIst !== null || wwSoll !== null
      ? `${wwIst !== null ? `${fmtDe(wwIst)}°` : "–"} / ${wwSoll !== null ? `${fmtDe(wwSoll)}°` : "–"}`
      : "–";

  return {
    title: "Warmwasserspeicher",
    pill: dhwCharging ? "Lädt aktiv" : cleanWwStatusLabel(ww.status_label),
    pillClass: dhwCharging ? "pill pill-heat" : "pill pill-water",
    kvs: [
      ["WW-Status", wwPushActive ? "Einmalladung" : ww.status_label ? String(ww.status_label) : "–"],
      ["Speicher Ist / Soll", wwStoragePair],
      ["1× WW-Push", wwPushActive ? "Aktiv" : "Bereit"],
      ["Weichen-Modus", dhwCharging ? "Bypass aktiv" : "Regelbetrieb"],
    ],
  };
}

const INSPECTOR_BUILDERS = {
  kessel: buildKesselInspector,
  weiche: buildWeicheInspector,
  hk1: buildHk1Inspector,
  ww: buildWwInspector,
};

function renderHydraulicsInspector(data) {
  const inspectorEl = document.getElementById("hyd-inspector");
  if (!inspectorEl) return;

  if (!inspectorEl.hasAttribute("aria-live")) {
    inspectorEl.setAttribute("aria-live", "polite");
  }

  const safeData = data && typeof data === "object" ? data : {};
  const t = safeData.telemetry || {};
  const ctx = {
    safeData,
    t,
    kpis: safeData.kpis || {},
    hk1: safeData.hk1 || {},
    ww: safeData.ww || {},
    wtc: safeData.wtc || {},
    dhwCharging: isDhwCharging(safeData),
    flameActive: isBurnerActive(t),
  };

  const builder = INSPECTOR_BUILDERS[getSelectedNode()] || buildKesselInspector;
  const info = builder(ctx);
  const safePillClass = ALLOWED_PILL_CLASSES.has(info.pillClass)
    ? info.pillClass
    : "pill pill-neutral";

  const kvHtml = info.kvs
    .map(
      ([label, val]) =>
        `<div class="hyd-kv">` +
        `<span class="hyd-kv-k">${escapeHtml(label)}</span>` +
        `<span class="hyd-kv-v">${escapeHtml(val)}</span>` +
        `</div>`
    )
    .join("");

  inspectorEl.innerHTML =
    `<div class="hyd-inspector-head">` +
    `<span class="hyd-inspector-title">${escapeHtml(info.title)}</span>` +
    `<span class="${safePillClass}">${escapeHtml(info.pill)}</span>` +
    `</div>` +
    `<div class="hyd-inspector-grid">${kvHtml}</div>`;
}

function renderCondensingBadges({ dhwCharging, kpis, ruecklauf }) {
  const hasSignal =
    dhwCharging || typeof kpis.condensing_active === "boolean" || ruecklauf !== null;
  const condensingActive =
    typeof kpis.condensing_active === "boolean"
      ? kpis.condensing_active
      : ruecklauf !== null && ruecklauf < 55.0;

  const badgeLabel = dhwCharging
    ? "WW-Ladebetrieb"
    : !hasSignal
    ? "–"
    : condensingActive
    ? "Brennwert aktiv"
    : "Kein Brennwert";
  const badgePillClass = dhwCharging
    ? "pill pill-water"
    : !hasSignal
    ? "pill pill-neutral"
    : condensingActive
    ? "pill pill-ok"
    : "pill pill-neutral";

  const condBadge = document.getElementById("dash-condensing-badge");
  const condText = document.getElementById("dash-condensing-text");
  if (condText) {
    condText.textContent = badgeLabel;
  } else if (condBadge) {
    condBadge.textContent = badgeLabel;
  }
  if (condBadge) {
    condBadge.className = badgePillClass;
  }

  const deskCondPill = document.getElementById("desk-condensing-pill");
  if (deskCondPill) {
    const rlSuffix = ruecklauf !== null ? ` · RL ${fmtDe(ruecklauf)} °C` : "";
    deskCondPill.textContent = hasSignal ? `${badgeLabel}${rlSuffix}` : "–";
    deskCondPill.className = badgePillClass;
  }
}

function renderSchematicValues({ t, kpis, hk1, ww, dhwCharging, flameActive }) {
  const vorlauf = toFiniteNumber(t.vorlauf_temp);
  const ruecklauf = toFiniteNumber(t.ruecklauf_temp);
  const abgas = toFiniteNumber(t.abgas_temp);
  const modVal = toFiniteNumber(t.modulation);
  const flameVal = toFiniteNumber(t.flamme);
  const rawPower = toFiniteNumber(t.waermeleistung_kw);
  const shownPowerKw = flameActive ? rawPower : 0;

  const deltaWeiche = toFiniteNumber(kpis.delta_weiche_k);
  const pumpPct = toFiniteNumber(t.pumpe_leistung);
  const flowLh = toFiniteNumber(t.volumenstrom_lh);
  const spreadK = toFiniteNumber(kpis.spread_k);
  const pressureBar = toFiniteNumber(t.wasserdruck_bar);
  const dewMargin = toFiniteNumber(kpis.dew_point_margin_k);

  const hk1Vl = toFiniteNumber(hk1.vorlaufist ?? t.hk1_vorlauf_temp);
  const hk1Soll = toFiniteNumber(hk1.vorlaufsoll_aktuell ?? t.hk1_vorlauf_soll);
  const wwIst = toFiniteNumber(ww.ist_temp);
  const wwSoll = toFiniteNumber(ww.soll_aktuell);

  // Node 1: WTC Kessel
  setText("dash-vorlauf", vorlauf !== null ? `${fmtDe(vorlauf)} °C` : "–");

  const kesselModEl = document.getElementById("fn-kessel-mod");
  if (kesselModEl) {
    if (flameActive) {
      const modStr = modVal !== null ? `${Math.round(modVal)} %` : "– %";
      const kwStr = shownPowerKw !== null ? `${fmtDe(shownPowerKw)} kW` : "– kW";
      kesselModEl.textContent = `${modStr} · ${kwStr}`;
      kesselModEl.setAttribute("fill", "var(--heat)");
    } else if (modVal !== null || flameVal !== null) {
      kesselModEl.textContent = "Aus · Standby";
      kesselModEl.setAttribute("fill", "var(--text-secondary)");
    } else {
      kesselModEl.textContent = "–";
      kesselModEl.setAttribute("fill", "var(--text-secondary)");
    }
  }

  setText("fn-kessel-abgas", abgas !== null ? `Abgas ${fmtDe(abgas)}°` : "Abgas –");

  const rlEl = document.getElementById("dash-ruecklauf");
  if (rlEl) {
    rlEl.textContent = ruecklauf !== null ? `${fmtDe(ruecklauf)} °C` : "–";
    const rlColor = dhwCharging
      ? "var(--water)"
      : ruecklauf === null
      ? "var(--text-secondary)"
      : ruecklauf < 55
      ? "var(--ok)"
      : "var(--warn)";
    rlEl.setAttribute("fill", rlColor);
  }

  // Node 2: Hydraulische Weiche
  const weicheBadgeEl = document.getElementById("dash-weiche-badge");
  if (weicheBadgeEl) {
    weicheBadgeEl.textContent = dhwCharging
      ? "Bypass"
      : deltaWeiche !== null
      ? `${deltaWeiche >= 0 ? "+" : ""}${fmtDe(deltaWeiche)} K`
      : "–";
    weicheBadgeEl.setAttribute("fill", dhwCharging ? "var(--water)" : "var(--text-primary)");
  }

  const weicheStEl = document.getElementById("fn-weiche-st");
  if (weicheStEl) {
    if (dhwCharging || kpis.weiche_status === "dhw_bypass") {
      weicheStEl.textContent = "WW-Vorrang";
      weicheStEl.setAttribute("fill", "var(--water)");
    } else if (kpis.weiche_status === "optimal") {
      weicheStEl.textContent = "Balance";
      weicheStEl.setAttribute("fill", "var(--ok)");
    } else if (kpis.weiche_status === "warning") {
      weicheStEl.textContent = "Erhöht";
      weicheStEl.setAttribute("fill", "var(--warn)");
    } else if (deltaWeiche !== null) {
      weicheStEl.textContent = "Ruhe";
      weicheStEl.setAttribute("fill", "var(--text-secondary)");
    } else {
      weicheStEl.textContent = "–";
      weicheStEl.setAttribute("fill", "var(--text-secondary)");
    }
  }

  setText("fn-weiche-p", pressureBar !== null ? `${fmtDe(pressureBar, 2)} bar` : "–");
  setText("fn-weiche-pump", pumpPct !== null ? `Pumpe ${Math.round(pumpPct)} %` : "Pumpe –");

  // Node 3: HK 1
  setText("fn-hk1-vl", hk1Vl !== null ? `${fmtDe(hk1Vl)} °C` : "–");
  setText("fn-hk1-sub", hk1Soll !== null ? `Soll ${fmtDe(hk1Soll)}°` : "Soll –");
  setText("dash-hk1-vl-note", hk1Vl !== null ? `HK1 Ist: ${fmtDe(hk1Vl)} °C` : "HK1 Ist: –");

  // Node 4: Warmwasser
  setText("fn-ww-ist", wwIst !== null ? `${fmtDe(wwIst)} °C` : "–");
  const wwSollText = wwSoll !== null ? `${fmtDe(wwSoll, 0)}°` : "–";
  setText("fn-ww-sub", `Soll ${wwSollText} · ${dhwCharging ? "Lädt" : "Bereit"}`);

  // Return line & dew-point chip
  const rlChipText = ruecklauf !== null ? `RL ${fmtDe(ruecklauf)}°` : "RL –";
  const dewText = dhwCharging
    ? `${rlChipText} · WW-Ladung`
    : dewMargin === null
    ? rlChipText
    : dewMargin >= 0
    ? `${rlChipText} · Taupunkt +${fmtDe(dewMargin)} K`
    : `${rlChipText} · Über Taupunkt`;

  const rlTextFill = dhwCharging
    ? "var(--water)"
    : dewMargin === null
    ? "var(--text-secondary)"
    : dewMargin >= 0
    ? "var(--ok)"
    : "var(--warn)";
  const rlStroke = dhwCharging
    ? "var(--water-graphic)"
    : dewMargin === null
    ? "var(--hairline-strong)"
    : dewMargin >= 0
    ? "var(--ok-graphic)"
    : "var(--warn-graphic)";

  const dewNoteEl = document.getElementById("dash-dewpoint-note");
  if (dewNoteEl) {
    dewNoteEl.textContent = dewText;
    dewNoteEl.setAttribute("fill", rlTextFill);
  }
  const rlChipEl = document.getElementById("hyd-rl-chip");
  if (rlChipEl) {
    rlChipEl.setAttribute("stroke", rlStroke);
  }

  // Permanent 1-line hydraulics footer (.hyd-meta-foot)
  setText("dash-spread-badge", spreadK !== null ? `ΔT: ${fmtDe(spreadK)} K` : "ΔT: –");
  setText("dash-pump-pct", pumpPct !== null ? `${Math.round(pumpPct)} %` : "–");
  setText("dash-flow-lh", flowLh !== null ? `${Math.round(flowLh)} l/h` : "–");

  return { rlStroke, ruecklauf };
}

function applyPipeState(pipeEl, arrowEl, { stroke, width, opacity, dasharray, bypass, dimmed }) {
  if (pipeEl) {
    pipeEl.classList.toggle("is-bypass", Boolean(bypass));
    pipeEl.classList.toggle("is-dimmed", Boolean(dimmed));
    setSvgAttr(pipeEl, "stroke", stroke);
    setSvgAttr(pipeEl, "stroke-width", width);
    setSvgAttr(pipeEl, "opacity", opacity);
    setSvgAttr(pipeEl, "stroke-dasharray", dasharray);
  }
  if (arrowEl) {
    arrowEl.classList.toggle("is-bypass", Boolean(bypass));
    arrowEl.classList.toggle("is-dimmed", Boolean(dimmed));
    setSvgAttr(arrowEl, "stroke", stroke);
    setSvgAttr(arrowEl, "opacity", opacity);
  }
}

function syncPipeHighlighting({ dhwCharging, flameActive, rlStroke }) {
  applyPipeState(
    document.getElementById("hyd-pipe-kessel"),
    document.getElementById("hyd-pipe-kessel-arrow"),
    {
      stroke: "var(--heat-graphic)",
      width: flameActive || dhwCharging ? "3.8" : "3.5",
      opacity: flameActive || dhwCharging ? "1" : "0.75",
      dasharray: null,
      bypass: dhwCharging,
      dimmed: false,
    }
  );

  applyPipeState(
    document.getElementById("hyd-pipe-hk1"),
    document.getElementById("hyd-pipe-hk1-arrow"),
    {
      stroke: "var(--heat-graphic)",
      width: "3.2",
      opacity: dhwCharging ? "0.32" : "1",
      dasharray: dhwCharging ? "4 4" : null,
      bypass: false,
      dimmed: dhwCharging,
    }
  );

  applyPipeState(
    document.getElementById("hyd-pipe-ww"),
    document.getElementById("hyd-pipe-ww-arrow"),
    {
      stroke: "var(--water-graphic)",
      width: dhwCharging ? "3.8" : "3.2",
      opacity: dhwCharging ? "1" : "0.55",
      dasharray: null,
      bypass: dhwCharging,
      dimmed: !dhwCharging,
    }
  );

  const pipeRl = document.getElementById("hyd-pipe-rl");
  const pipeRlArrow = document.getElementById("hyd-pipe-rl-arrow");
  if (pipeRl) {
    pipeRl.classList.toggle("is-bypass", dhwCharging);
    setSvgAttr(pipeRl, "stroke", rlStroke);
  }
  if (pipeRlArrow) {
    pipeRlArrow.classList.toggle("is-bypass", dhwCharging);
    setSvgAttr(pipeRlArrow, "stroke", rlStroke);
  }
}

/**
 * Bind click and keyboard interactions (`Enter`, `Space`, `Arrow*`, `Home`, `End`)
 * on all 4 hydraulic node elements (`[data-hyd-node]`).
 */
export function initHydraulics() {
  if (!HYD_NODE_ORDER.includes(state.hydSelectedNode)) {
    state.hydSelectedNode = "kessel";
  }

  document.querySelectorAll("[data-hyd-node]").forEach((node) => {
    if (_boundHydNodes.has(node)) return;
    _boundHydNodes.add(node);

    node.addEventListener("click", () => {
      const nodeId = node.getAttribute("data-hyd-node");
      if (nodeId) selectHydNode(nodeId, false);
    });

    node.addEventListener("keydown", (event) => {
      const nodeId = node.getAttribute("data-hyd-node");
      if (!nodeId) return;
      const idx = HYD_NODE_ORDER.indexOf(nodeId);
      if (idx === -1) return;

      if (event.key === "Enter") {
        event.preventDefault();
        selectHydNode(nodeId, false);
      } else if (event.key === " " || event.key === "Spacebar") {
        event.preventDefault();
      } else if (event.key === "ArrowRight" || event.key === "ArrowDown") {
        event.preventDefault();
        const nextId = HYD_NODE_ORDER[(idx + 1) % HYD_NODE_ORDER.length];
        selectHydNode(nextId, true);
      } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
        event.preventDefault();
        const prevId = HYD_NODE_ORDER[(idx - 1 + HYD_NODE_ORDER.length) % HYD_NODE_ORDER.length];
        selectHydNode(prevId, true);
      } else if (event.key === "Home") {
        event.preventDefault();
        selectHydNode(HYD_NODE_ORDER[0], true);
      } else if (event.key === "End") {
        event.preventDefault();
        selectHydNode(HYD_NODE_ORDER[HYD_NODE_ORDER.length - 1], true);
      }
    });

    node.addEventListener("keyup", (event) => {
      if (event.key === " " || event.key === "Spacebar") {
        event.preventDefault();
        const nodeId = node.getAttribute("data-hyd-node");
        if (nodeId) selectHydNode(nodeId, false);
      }
    });
  });

  syncNodeSelectionUI(getSelectedNode());
  renderHydraulicsInspector(lastLiveData || {});
}

/**
 * Hydrate the interactive hydraulic schematic, condensing badges, footer bar,
 * pipe states, and inline inspector from a `/api/live` payload.
 */
export function renderHydraulics(data) {
  const safeData = data && typeof data === "object" ? data : {};
  lastLiveData = safeData;

  const t = safeData.telemetry || {};
  const kpis = safeData.kpis || {};
  const hk1 = safeData.hk1 || {};
  const ww = safeData.ww || {};

  const dhwCharging = isDhwCharging(safeData);
  const flameActive = isBurnerActive(t);
  const { rlStroke, ruecklauf } = renderSchematicValues({
    t,
    kpis,
    hk1,
    ww,
    dhwCharging,
    flameActive,
  });

  renderCondensingBadges({ dhwCharging, kpis, ruecklauf });
  syncPipeHighlighting({ dhwCharging, flameActive, rlStroke });
  syncNodeSelectionUI(getSelectedNode());
  renderHydraulicsInspector(safeData);
}
