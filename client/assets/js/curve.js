/* Dial gauge display (thermal SVG path + WebKit-safe gradient) and HK1 heating curve SVG renderer. */

import { fmtDe, state } from "./state.js?v=37";
import { getResolvedTheme } from "./theme.js?v=37";

const DIAL_MIN_TEMP = 16.0;
const DIAL_MAX_TEMP = 25.0;
const DIAL_CX = 90;
const DIAL_CY = 90;
const DIAL_RADIUS = 76;
const DIAL_START_DEG = 135;
const DIAL_SWEEP_DEG = 270;
const DIAL_MODIFIED_THRESHOLD = 0.05;

const THERMAL_STOPS_DARK = [
  [64, 156, 255], // #409cff (0%)
  [255, 159, 10], // #ff9f0a (54%)
  [255, 69, 58], // #ff453a (100%)
];

const THERMAL_STOPS_LIGHT = [
  [0, 102, 204], // #0066cc (0%)
  [234, 88, 12], // #ea580c (54%)
  [220, 38, 38], // #dc2626 (100%)
];

function tempToPct(temp) {
  const num = Number(temp);
  if (!Number.isFinite(num)) return 0;
  return Math.max(0, Math.min(1, (num - DIAL_MIN_TEMP) / (DIAL_MAX_TEMP - DIAL_MIN_TEMP)));
}

export function polarToCartesian(cx, cy, r, angleDeg) {
  const rad = (angleDeg * Math.PI) / 180;
  return {
    x: cx + r * Math.cos(rad),
    y: cy + r * Math.sin(rad),
  };
}

export function describeArc(cx, cy, r, startAngle, endAngle) {
  const sweep = Math.max(0.01, Math.min(359.99, endAngle - startAngle));
  const start = polarToCartesian(cx, cy, r, startAngle);
  const end = polarToCartesian(cx, cy, r, startAngle + sweep);
  const largeArcFlag = sweep > 180 ? 1 : 0;
  return `M ${start.x.toFixed(2)} ${start.y.toFixed(2)} A ${r} ${r} 0 ${largeArcFlag} 1 ${end.x.toFixed(2)} ${end.y.toFixed(2)}`;
}

function describeDialArc(pct) {
  const clamped = Math.max(0.004, Math.min(1, Number.isFinite(pct) ? pct : 0));
  return describeArc(
    DIAL_CX,
    DIAL_CY,
    DIAL_RADIUS,
    DIAL_START_DEG,
    DIAL_START_DEG + clamped * DIAL_SWEEP_DEG
  );
}

export function thermalColorAt(pct, isDark) {
  const dark = isDark === undefined ? getResolvedTheme() === "dark" : Boolean(isDark);
  const stops = dark ? THERMAL_STOPS_DARK : THERMAL_STOPS_LIGHT;
  const t = Number.isFinite(Number(pct)) ? Math.max(0, Math.min(1, Number(pct))) : 0;
  const [a, b, factor] =
    t <= 0.54 ? [stops[0], stops[1], t / 0.54] : [stops[1], stops[2], (t - 0.54) / 0.46];
  const r = Math.round(a[0] + (b[0] - a[0]) * factor);
  const g = Math.round(a[1] + (b[1] - a[1]) * factor);
  const bl = Math.round(a[2] + (b[2] - a[2]) * factor);
  return `rgb(${r}, ${g}, ${bl})`;
}

export function syncDialGradient(resolvedTheme) {
  if (typeof document === "undefined") return;
  const isDark = (resolvedTheme || getResolvedTheme()) === "dark";
  const coolStop = document.getElementById("dialGradCool");
  const warmStop = document.getElementById("dialGradWarm");
  const hotStop = document.getElementById("dialGradHot");
  if (coolStop) coolStop.setAttribute("stop-color", isDark ? "#409cff" : "#0066cc");
  if (warmStop) warmStop.setAttribute("stop-color", isDark ? "#ff9f0a" : "#ea580c");
  if (hotStop) hotStop.setAttribute("stop-color", isDark ? "#ff453a" : "#dc2626");

  const thumbEl = document.getElementById("tempGaugeThumb");
  if (thumbEl && Number.isFinite(Number(state.targetRoomTemp))) {
    thumbEl.setAttribute("stroke", thermalColorAt(tempToPct(state.targetRoomTemp), isDark));
  }
}

// Dial Gauge Arc Helper (270 deg arc from 135 deg to 405 deg, r=76 around 90,90)
export function updateDialDisplay(temp, fromServer) {
  const numTemp = Number(temp);
  if (temp === null || temp === undefined || temp === "" || !Number.isFinite(numTemp)) {
    return;
  }
  const rounded = Math.round(numTemp * 2) / 2;
  state.targetRoomTemp = Math.max(DIAL_MIN_TEMP, Math.min(DIAL_MAX_TEMP, rounded));
  if (fromServer) {
    state.serverRoomTemp = state.targetRoomTemp;
  }

  if (typeof document === "undefined") return;

  const formattedTemp = fmtDe(state.targetRoomTemp, 1);
  const valEl = document.getElementById("targetTempVal");
  if (valEl) valEl.textContent = formattedTemp;

  const dialSurface = document.getElementById("dial-touch-surface");
  if (dialSurface) {
    dialSurface.setAttribute("aria-valuenow", state.targetRoomTemp.toFixed(1));
    dialSurface.setAttribute("aria-valuetext", `${formattedTemp} Grad Celsius`);
  }

  const resolvedTheme = getResolvedTheme();
  const isDark = resolvedTheme === "dark";
  syncDialGradient(resolvedTheme);

  const rawServer = Number(state.serverRoomTemp);
  const serverTemp = Number.isFinite(rawServer)
    ? Math.max(DIAL_MIN_TEMP, Math.min(DIAL_MAX_TEMP, rawServer))
    : state.targetRoomTemp;
  const isModified = Math.abs(state.targetRoomTemp - serverTemp) >= DIAL_MODIFIED_THRESHOLD;

  const pct = tempToPct(state.targetRoomTemp);
  const ghostPct = tempToPct(serverTemp);

  const arcEl = document.getElementById("tempGaugeArc");
  if (arcEl) {
    arcEl.setAttribute("d", describeDialArc(pct));
  }

  const ghostArcEl = document.getElementById("tempGaugeGhostArc");
  if (ghostArcEl) {
    ghostArcEl.setAttribute("d", isModified ? describeDialArc(ghostPct) : "");
    ghostArcEl.setAttribute("opacity", isModified ? "0.35" : "0");
    ghostArcEl.style.opacity = isModified ? "0.35" : "0";
  }

  const thumbEl = document.getElementById("tempGaugeThumb");
  if (thumbEl) {
    const pt = polarToCartesian(
      DIAL_CX,
      DIAL_CY,
      DIAL_RADIUS,
      DIAL_START_DEG + pct * DIAL_SWEEP_DEG
    );
    thumbEl.setAttribute("cx", pt.x.toFixed(2));
    thumbEl.setAttribute("cy", pt.y.toFixed(2));
    thumbEl.setAttribute("stroke", thermalColorAt(pct, isDark));
  }

  const ghostDotEl = document.getElementById("tempGaugeGhostDot");
  if (ghostDotEl) {
    const pt = polarToCartesian(
      DIAL_CX,
      DIAL_CY,
      DIAL_RADIUS,
      DIAL_START_DEG + ghostPct * DIAL_SWEEP_DEG
    );
    ghostDotEl.setAttribute("cx", pt.x.toFixed(2));
    ghostDotEl.setAttribute("cy", pt.y.toFixed(2));
    ghostDotEl.setAttribute("opacity", isModified ? "0.95" : "0");
  }

  const applyBtn = document.getElementById("btn-apply-room-temp");
  const cancelBtn = document.getElementById("btn-cancel-room-temp");
  const confirmBar = document.getElementById("confirm-bar");
  if (applyBtn) {
    if (isModified) {
      applyBtn.textContent = `${formattedTemp} °C übernehmen`;
      applyBtn.disabled = false;
      applyBtn.hidden = false;
      applyBtn.classList.remove("is-hidden");
    } else {
      applyBtn.hidden = true;
      applyBtn.classList.add("is-hidden");
    }
  }
  if (cancelBtn) {
    cancelBtn.hidden = !isModified;
    cancelBtn.classList.toggle("is-hidden", !isModified);
  }
  if (confirmBar) {
    confirmBar.hidden = !isModified;
    confirmBar.classList.toggle("is-hidden", !isModified);
    confirmBar.style.display = isModified ? "flex" : "none";
  }
}

export function calculateFlowTemp(outdoorT, steepness, offset, roomTarget = 21.0) {
  const effectiveRoom =
    offset !== undefined && offset !== null && offset !== 0.0
      ? 21.0 + Number(offset)
      : Number(roomTarget || 21.0);
  const delta = Math.max(0, effectiveRoom - outdoorT);
  const flow = effectiveRoom + steepness * Math.pow(delta, 0.8) * 2.5;
  const clamped = Math.min(75.0, Math.max(25.0, flow));
  return Math.round(clamped * 2.0) / 2.0;
}

const CURVE_PRESET_KEYS = ["komfort", "normal", "absenk"];

const CURVE_PRESET_LABELS = {
  komfort: "Komfort",
  normal: "Normal",
  absenk: "Absenk",
};

const CURVE_COLORS_DARK = {
  komfort: "#ff9f0a",
  normal: "#409cff",
  absenk: "#30d158",
};

const CURVE_COLORS_LIGHT = {
  komfort: "#ea580c",
  normal: "#0066cc",
  absenk: "#15803d",
};

const CURVE_X_MIN = -20;
const CURVE_X_MAX = 20;
const CURVE_Y_MIN = 25;
const CURVE_Y_MAX = 75;
const CURVE_SVG_X_MIN = 40;
const CURVE_SVG_X_MAX = 328;
const CURVE_SVG_Y_MIN = 18;
const CURVE_SVG_Y_MAX = 178;

function resolveCurvePresetKey(presetKey) {
  if (presetKey && CURVE_COLORS_DARK[presetKey]) {
    return presetKey;
  }
  if (state.selectedCurvePreset && CURVE_COLORS_DARK[state.selectedCurvePreset]) {
    return state.selectedCurvePreset;
  }
  return "normal";
}

function resolveCurveTheme(resolvedTheme) {
  return resolvedTheme === "dark" || resolvedTheme === "light"
    ? resolvedTheme
    : getResolvedTheme();
}

export function syncCurveGradient(presetKey, resolvedTheme) {
  if (typeof document === "undefined") return;
  const targetPreset = resolveCurvePresetKey(presetKey);
  const isDark = resolveCurveTheme(resolvedTheme) === "dark";
  const palette = isDark ? CURVE_COLORS_DARK : CURVE_COLORS_LIGHT;
  const activeColor = palette[targetPreset] || palette.normal;

  const mainCurve = document.getElementById("path-main-curve");
  if (mainCurve) {
    mainCurve.setAttribute("stroke", activeColor);
  }

  const gradTop = document.getElementById("curveGradTop");
  if (gradTop) {
    gradTop.setAttribute("stop-color", activeColor);
    gradTop.setAttribute("stop-opacity", "0.24");
  }

  const gradBot = document.getElementById("curveGradBot");
  if (gradBot) {
    gradBot.setAttribute("stop-color", activeColor);
    gradBot.setAttribute("stop-opacity", "0.0");
  }

  for (const key of CURVE_PRESET_KEYS) {
    const refEl = document.getElementById(`path-ref-curve-${key}`);
    if (refEl) {
      refEl.setAttribute("stroke", palette[key]);
    }
  }
}

function updateCurvePresetBadges() {
  if (typeof document === "undefined") return;
  for (const key of CURVE_PRESET_KEYS) {
    const badgeEl = document.getElementById(`badge-curve-${key}-tv`);
    if (!badgeEl) continue;
    const presetData = state.curvePresets && state.curvePresets[key];
    let rawFlow = null;
    if (
      presetData &&
      presetData.steepness !== null &&
      presetData.steepness !== undefined &&
      presetData.roomTarget !== null &&
      presetData.roomTarget !== undefined &&
      Number.isFinite(Number(presetData.steepness)) &&
      Number.isFinite(Number(presetData.roomTarget))
    ) {
      const off = Number.isFinite(Number(presetData.offset)) ? Number(presetData.offset) : 0.0;
      rawFlow = calculateFlowTemp(
        -14.0,
        Number(presetData.steepness),
        off,
        Number(presetData.roomTarget)
      );
    } else if (
      presetData &&
      presetData.targetFlow !== null &&
      presetData.targetFlow !== undefined &&
      Number.isFinite(Number(presetData.targetFlow))
    ) {
      rawFlow = Number(presetData.targetFlow);
    }
    const formatted = fmtDe(rawFlow, 0);
    badgeEl.textContent = formatted === "–" ? "–" : `${formatted} °C`;
  }
}

export function renderHeatingCurve(resolvedTheme) {
  if (typeof document === "undefined") return;

  const curPreset = resolveCurvePresetKey();
  const theme = resolveCurveTheme(resolvedTheme);
  const isDark = theme === "dark";
  const palette = isDark ? CURVE_COLORS_DARK : CURVE_COLORS_LIGHT;

  syncCurveGradient(curPreset, theme);
  updateCurvePresetSelectionUI(curPreset);
  updateCurvePresetBadges();

  const curData =
    state.curvePresets && (state.curvePresets[curPreset] || state.curvePresets.normal);
  if (
    !curData ||
    curData.steepness === null ||
    curData.steepness === undefined ||
    curData.roomTarget === null ||
    curData.roomTarget === undefined
  ) {
    return;
  }

  const activeRoom = Number(curData.roomTarget);
  const activeSteep = Number(curData.steepness);
  const activeOffset = Number.isFinite(Number(curData.offset)) ? Number(curData.offset) : 0.0;
  if (!Number.isFinite(activeRoom) || !Number.isFinite(activeSteep)) {
    return;
  }

  const mapX = (ta) =>
    CURVE_SVG_X_MIN +
    ((ta - CURVE_X_MIN) / (CURVE_X_MAX - CURVE_X_MIN)) *
      (CURVE_SVG_X_MAX - CURVE_SVG_X_MIN);
  const mapY = (tv) => {
    const clamped = Math.min(CURVE_Y_MAX, Math.max(CURVE_Y_MIN, tv));
    return (
      CURVE_SVG_Y_MAX -
      ((clamped - CURVE_Y_MIN) / (CURVE_Y_MAX - CURVE_Y_MIN)) *
        (CURVE_SVG_Y_MAX - CURVE_SVG_Y_MIN)
    );
  };

  const buildCurvePath = (st, off, rm) => {
    const pts = [];
    for (let t = CURVE_X_MIN; t <= CURVE_X_MAX; t += 2) {
      const tv = calculateFlowTemp(t, st, off, rm);
      pts.push({ x: mapX(t), y: mapY(tv) });
    }
    const pathD = pts
      .map((p, idx) => `${idx === 0 ? "M" : "L"} ${p.x.toFixed(1)} ${p.y.toFixed(1)}`)
      .join(" ");
    return { pathD, pts };
  };

  const { pathD, pts } = buildCurvePath(activeSteep, activeOffset, activeRoom);
  const areaD = `${pathD} L ${pts[pts.length - 1].x.toFixed(1)} ${CURVE_SVG_Y_MAX} L ${pts[0].x.toFixed(1)} ${CURVE_SVG_Y_MAX} Z`;

  const mainCurve = document.getElementById("path-main-curve");
  const curveArea = document.getElementById("path-curve-area");
  if (mainCurve) {
    mainCurve.setAttribute("d", pathD);
    mainCurve.setAttribute("stroke", palette[curPreset] || palette.normal);
  }
  if (curveArea) {
    curveArea.setAttribute("d", areaD);
  }

  for (const key of CURVE_PRESET_KEYS) {
    const refEl = document.getElementById(`path-ref-curve-${key}`);
    const presetData = state.curvePresets[key];
    if (!refEl) continue;
    refEl.setAttribute("stroke", palette[key]);
    if (
      key !== curPreset &&
      presetData &&
      presetData.steepness !== null &&
      presetData.steepness !== undefined &&
      presetData.roomTarget !== null &&
      presetData.roomTarget !== undefined &&
      Number.isFinite(Number(presetData.steepness)) &&
      Number.isFinite(Number(presetData.roomTarget))
    ) {
      const refOff = Number.isFinite(Number(presetData.offset))
        ? Number(presetData.offset)
        : 0.0;
      refEl.setAttribute(
        "d",
        buildCurvePath(
          Number(presetData.steepness),
          refOff,
          Number(presetData.roomTarget)
        ).pathD
      );
      refEl.style.display = "";
    } else {
      refEl.setAttribute("d", "");
      refEl.style.display = "none";
    }
  }

  const marker = document.getElementById("operating-marker");
  const outdoorNum = Number(state.outdoorTemp);
  if (
    marker &&
    state.outdoorTemp !== null &&
    state.outdoorTemp !== undefined &&
    state.outdoorTemp !== "" &&
    Number.isFinite(outdoorNum)
  ) {
    const curTv = calculateFlowTemp(outdoorNum, activeSteep, activeOffset, activeRoom);
    const mx = mapX(Math.max(CURVE_X_MIN, Math.min(CURVE_X_MAX, outdoorNum)));
    const my = mapY(curTv);
    marker.setAttribute("transform", `translate(${mx.toFixed(1)}, ${my.toFixed(1)})`);
    marker.style.display = "";
  } else if (marker) {
    marker.style.display = "none";
  }

  const steepEl = document.getElementById("val-steepness");
  if (steepEl) {
    steepEl.textContent = fmtDe(activeSteep, 2);
  }

  const offEl = document.getElementById("val-offset");
  if (offEl) {
    const displayOff = Math.abs(activeOffset) < 0.05 ? 0 : activeOffset;
    const offSign = displayOff >= 0 ? "+" : "";
    const formattedOff = fmtDe(displayOff, 1);
    offEl.textContent = formattedOff === "–" ? "–" : `${offSign}${formattedOff} K`;
  }

  const designFlow = calculateFlowTemp(-14.0, activeSteep, activeOffset, activeRoom);
  const expEl = document.getElementById("curve-explanation");
  if (expEl) {
    const pLabel = CURVE_PRESET_LABELS[curPreset] || "Normal";
    const strongLabel = document.createElement("strong");
    strongLabel.style.color = "var(--text-primary)";
    strongLabel.textContent = pLabel;
    const strongFlow = document.createElement("strong");
    strongFlow.style.color = "var(--text-primary)";
    strongFlow.textContent = `${fmtDe(designFlow, 1)} °C`;
    expEl.replaceChildren(
      document.createTextNode("Auslegung "),
      strongLabel,
      document.createTextNode(" (−14 °C): "),
      strongFlow,
      document.createTextNode(` · Raumsoll ${fmtDe(activeRoom, 1)} °C`)
    );
  }
}

export function updateCurvePresetSelectionUI(presetKey) {
  if (typeof document === "undefined") return;
  const activePreset = resolveCurvePresetKey(presetKey);

  document.querySelectorAll(".curve-preset-btn, .card-preset-btn").forEach((btn) => {
    const p = btn.getAttribute("data-curve-preset");
    const isSel = p === activePreset;
    btn.setAttribute("aria-pressed", String(isSel));
    btn.classList.toggle("is-active", isSel);
  });
}

export function selectCurvePreset(presetKey) {
  if (!state.curvePresets || !state.curvePresets[presetKey]) return;
  state.selectedCurvePreset = presetKey;
  state.userHasSelectedPreset = true;
  updateCurvePresetSelectionUI(presetKey);
  renderHeatingCurve();
}
