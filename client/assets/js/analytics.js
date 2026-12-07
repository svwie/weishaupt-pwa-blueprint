/* Analytics (Apple-Stocks uPlot time series + WEM energy archive + ADR-0006 efficiency index). */

import { escapeHtml, fmtDe, state } from "./state.js?v=37";
import { getResolvedTheme } from "./theme.js?v=37";

const UPLOT_HEIGHT = 224;
let uplotResizeObs = null;

function setHidden(el, shouldHide) {
  if (!el) return;
  const hide = Boolean(shouldHide);
  el.hidden = hide;
  el.classList.toggle("is-hidden", hide);
}

function getUplotContainerWidth(container) {
  if (!container) return 280;
  const cs = typeof getComputedStyle === "function" ? getComputedStyle(container) : null;
  const padX = cs ? (parseFloat(cs.paddingLeft) || 0) + (parseFloat(cs.paddingRight) || 0) : 0;
  return Math.max(280, Math.floor(container.clientWidth - padX));
}

export function updateUplotScrubReadout(plotData, idx, isScrubbing) {
  const isHydraulics = state.uplotMode === "hydraulics";
  const lblVl = document.getElementById("uplot-lbl-vl");
  const lblRl = document.getElementById("uplot-lbl-rl");
  const lblWw = document.getElementById("uplot-lbl-ww");
  const lblOut = document.getElementById("uplot-lbl-out");

  if (isHydraulics) {
    if (lblVl) lblVl.textContent = "Modulation";
    if (lblRl) lblRl.textContent = "Fluss";
    if (lblWw) lblWw.textContent = "Druck";
    if (lblOut) lblOut.textContent = "Spreizung";
  } else {
    if (lblVl) lblVl.textContent = "Vorlauf";
    if (lblRl) lblRl.textContent = "Rücklauf";
    if (lblWw) lblWw.textContent = "WW";
    if (lblOut) lblOut.textContent = "Außen";
  }

  const tsArr = (plotData && plotData[0]) || [];
  if (!tsArr.length) return;
  const safeIdx =
    idx !== null && idx !== undefined && idx >= 0 && idx < tsArr.length
      ? idx
      : tsArr.length - 1;

  const timeEl = document.getElementById("uplot-scrub-time");
  const hintEl = document.getElementById("uplot-scrub-hint");
  const vlEl = document.getElementById("uplot-val-vl");
  const rlEl = document.getElementById("uplot-val-rl");
  const wwEl = document.getElementById("uplot-val-ww");
  const outEl = document.getElementById("uplot-val-out");

  const epochSec = tsArr[safeIdx];
  if (timeEl && epochSec) {
    const dt = new Date(epochSec * 1000);
    timeEl.textContent = dt.toLocaleString("de-DE", {
      day: "2-digit",
      month: "2-digit",
      year: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  }
  if (hintEl) {
    const scrubbing = Boolean(isScrubbing);
    hintEl.textContent = scrubbing
      ? `Punkt ${safeIdx + 1} / ${tsArr.length}`
      : "Tippen & halten zum Scrubben";
    hintEl.className = scrubbing ? "stocks-scrub-hint is-scrubbing" : "stocks-scrub-hint";
  }

  const fmtVal = (val, digits, unit, signed = false) => {
    const formatted = fmtDe(val, digits, "");
    if (!formatted) return `– ${unit}`;
    if (signed && !formatted.startsWith("-") && Number(val) >= 0) {
      return `+${formatted} ${unit}`;
    }
    return `${formatted} ${unit}`;
  };

  if (isHydraulics) {
    if (vlEl) vlEl.textContent = fmtVal(plotData[1]?.[safeIdx], 0, "%");
    if (rlEl) rlEl.textContent = fmtVal(plotData[2]?.[safeIdx], 0, "l/h");
    if (wwEl) wwEl.textContent = fmtVal(plotData[3]?.[safeIdx], 2, "bar");
    if (outEl) outEl.textContent = fmtVal(plotData[4]?.[safeIdx], 1, "K");
  } else {
    if (vlEl) vlEl.textContent = fmtVal(plotData[1]?.[safeIdx], 1, "°C");
    if (rlEl) rlEl.textContent = fmtVal(plotData[2]?.[safeIdx], 1, "°C");
    if (wwEl) wwEl.textContent = fmtVal(plotData[3]?.[safeIdx], 1, "°C");
    if (outEl) outEl.textContent = fmtVal(plotData[4]?.[safeIdx], 1, "°C", true);
  }
}

export function bindUplotTouchScrubber(u, plotData) {
  const over = u && u.over;
  if (!over) return;

  over.tabIndex = 0;
  over.setAttribute(
    "aria-label",
    state.uplotMode === "hydraulics"
      ? "Hydraulikverlauf Messpunkte durchsuchen (Tippen und ziehen oder Pfeiltasten links/rechts)"
      : "Temperaturverlauf Messpunkte durchsuchen (Tippen und ziehen oder Pfeiltasten links/rechts)"
  );

  let lastIdx = -1;
  let isDragging = false;
  let touchStartX = 0;
  let touchStartY = 0;

  const scrubAtClientPos = (clientX, clientY, activeDrag) => {
    const rect = over.getBoundingClientRect();
    if (!rect.width) return;
    const left = Math.max(0, Math.min(clientX - rect.left, rect.width));
    const top = Math.max(0, Math.min(clientY - rect.top, rect.height));
    u.setCursor({ left, top });
    const idx = u.posToIdx(left);
    if (idx !== lastIdx) {
      lastIdx = idx;
      if (activeDrag && typeof navigator !== "undefined" && navigator.vibrate) {
        try {
          navigator.vibrate(5);
        } catch (_) {
          // ignore unsupported vibration
        }
      }
    }
    updateUplotScrubReadout(plotData, idx, activeDrag);
  };

  over.addEventListener("pointerdown", (e) => {
    if (e.button !== 0 && e.pointerType === "mouse") return;
    if (e.pointerType === "touch") return; // Touch is handled by touchstart/touchmove with directional pan-y scroll
    isDragging = true;
    over.classList.add("dragging");
    try {
      over.setPointerCapture(e.pointerId);
    } catch (_) {
      // fallback if pointer capture unavailable
    }
    scrubAtClientPos(e.clientX, e.clientY, true);
  });

  over.addEventListener("pointermove", (e) => {
    if (e.pointerType === "touch") return;
    const captured =
      (over.hasPointerCapture && over.hasPointerCapture(e.pointerId)) || isDragging;
    if (!captured && e.pointerType !== "mouse") return;
    scrubAtClientPos(e.clientX, e.clientY, captured);
  });

  const endScrub = () => {
    if (!isDragging) return;
    isDragging = false;
    over.classList.remove("dragging");
    updateUplotScrubReadout(plotData, u.cursor?.idx, false);
  };

  over.addEventListener("lostpointercapture", endScrub);
  over.addEventListener("pointerup", endScrub);
  over.addEventListener("pointercancel", endScrub);

  // Explicit iOS Safari touch-and-hold slide fallback with vertical pan-y scroll support
  over.addEventListener(
    "touchstart",
    (e) => {
      if (!e.touches || !e.touches.length) return;
      const t = e.touches[0];
      touchStartX = t.clientX;
      touchStartY = t.clientY;
      isDragging = true;
      over.classList.add("dragging");
      scrubAtClientPos(t.clientX, t.clientY, true);
    },
    { passive: true }
  );

  over.addEventListener(
    "touchmove",
    (e) => {
      if (!e.touches || !e.touches.length) return;
      const t = e.touches[0];
      const dx = t.clientX - touchStartX;
      const dy = t.clientY - touchStartY;
      // If movement is predominantly vertical, allow natural page scroll (do not preventDefault)
      if (Math.abs(dy) > Math.abs(dx)) {
        if (isDragging) {
          isDragging = false;
          over.classList.remove("dragging");
        }
        return;
      }
      if (e.cancelable) e.preventDefault();
      scrubAtClientPos(t.clientX, t.clientY, true);
    },
    { passive: false }
  );

  over.addEventListener("touchend", endScrub, { passive: true });
  over.addEventListener("touchcancel", endScrub, { passive: true });

  // Keyboard navigation support
  over.addEventListener("keydown", (e) => {
    const tsArr = (plotData && plotData[0]) || [];
    if (!tsArr.length) return;
    const curIdx =
      u.cursor && u.cursor.idx !== null && u.cursor.idx !== undefined
        ? u.cursor.idx
        : tsArr.length - 1;
    let nextIdx = null;
    if (e.key === "ArrowLeft") nextIdx = Math.max(0, curIdx - 1);
    else if (e.key === "ArrowRight") nextIdx = Math.min(tsArr.length - 1, curIdx + 1);
    else if (e.key === "Home") nextIdx = 0;
    else if (e.key === "End") nextIdx = tsArr.length - 1;
    if (nextIdx !== null) {
      e.preventDefault();
      const left = u.valToPos(tsArr[nextIdx], "x");
      u.setCursor({ left, top: 40 });
      updateUplotScrubReadout(plotData, nextIdx, true);
    }
  });
}

export function setupUplotResizeObserver() {
  const container = document.getElementById("uplot-container");
  if (!container || typeof ResizeObserver === "undefined" || uplotResizeObs) return;
  uplotResizeObs = new ResizeObserver((entries) => {
    if (container.offsetParent === null) return;
    for (const entry of entries) {
      const width = Math.max(280, Math.floor(entry.contentRect.width));
      if (
        state.uplotInstance &&
        width > 200 &&
        Math.abs(state.uplotInstance.width - width) > 4
      ) {
        state.uplotInstance.setSize({ width, height: UPLOT_HEIGHT });
      }
    }
  });
  uplotResizeObs.observe(container);
}

export function renderUplotChart(hist) {
  const container = document.getElementById("uplot-container");
  if (!container || typeof window.uPlot === "undefined" || !hist) return;

  container.classList.add("uplot-surface");

  const countEl = document.getElementById("uplot-point-count");
  const sampleCount = (hist.timestamps || []).length;
  if (countEl) {
    countEl.textContent =
      sampleCount === 1 ? "1 Messpunkt" : `${sampleCount.toLocaleString("de-DE")} Messpunkte`;
  }

  // Defer canvas init while #view-analytics is hidden so width is never 0 px (R8)
  if (container.offsetParent === null) return;

  const isHydraulics = state.uplotMode === "hydraulics";
  let ts = hist.timestamps || [];
  let vorlauf = hist.vorlauf || [];
  let ruecklauf = hist.ruecklauf || [];
  let ww = hist.warmwasser || [];
  let aussen = hist.aussen || [];
  let mod = hist.modulation || ts.map(() => 0);
  let flow = hist.volumenstrom || ts.map(() => 0);
  let press = hist.wasserdruck || ts.map(() => null);
  let dt =
    hist.spreizung ||
    vorlauf.map((v, i) =>
      v != null && ruecklauf[i] != null ? +(Number(v) - Number(ruecklauf[i])).toFixed(2) : null
    );

  // If only 1 sample exists so far, synthesize a 2-point flat line so uPlot renders axes & line cleanly
  if (ts.length === 1) {
    ts = [ts[0] - 60, ts[0]];
    vorlauf = [vorlauf[0], vorlauf[0]];
    ruecklauf = [ruecklauf[0], ruecklauf[0]];
    ww = [ww[0], ww[0]];
    aussen = [aussen[0], aussen[0]];
    mod = [mod[0], mod[0]];
    flow = [flow[0], flow[0]];
    press = [press[0], press[0]];
    dt = [dt[0], dt[0]];
  }

  const plotData = isHydraulics
    ? [ts, mod, flow, press, dt]
    : [ts, vorlauf, ruecklauf, ww, aussen];

  const width = getUplotContainerWidth(container);
  const isDark = getResolvedTheme() === "dark";
  const cHeat = isDark ? "#ff9f0a" : "#ea580c";
  const cAccent = isDark ? "#409cff" : "#0066cc";
  const cOk = isDark ? "#30d158" : "#15803d";
  const cMuted = isDark ? "#8e8e93" : "#6e6e73";
  const axisText = isDark ? "#8e8e93" : "#6e6e73";
  const gridColor = isDark ? "rgba(255, 255, 255, 0.08)" : "rgba(0, 0, 0, 0.07)";

  const makeGrad = (topColor) => (u) => {
    if (
      !u ||
      !u.bbox ||
      !Number.isFinite(u.bbox.top) ||
      !Number.isFinite(u.bbox.height) ||
      u.bbox.height <= 0
    ) {
      return topColor;
    }
    const g = u.ctx.createLinearGradient(0, u.bbox.top, 0, u.bbox.top + u.bbox.height);
    g.addColorStop(0, topColor);
    g.addColorStop(1, "rgba(0, 0, 0, 0)");
    return g;
  };

  const opts = {
    width,
    height: UPLOT_HEIGHT,
    padding: [12, 6, 0, 0],
    legend: { show: false },
    cursor: {
      lock: true,
      drag: { x: false, y: false },
      points: { size: 7, width: 2 },
    },
    scales: isHydraulics
      ? {
          x: { time: true },
          y: {
            range: (u, min, max) => [
              Math.min(0, Number.isFinite(min) ? min : 0),
              Math.max(100, Number.isFinite(max) ? max : 100),
            ],
          },
          flow: { auto: true },
          p: {
            range: (u, min, max) => [
              Math.min(0.8, Number.isFinite(min) ? min : 0.8),
              Math.max(2.2, Number.isFinite(max) ? max : 2.2),
            ],
          },
        }
      : {
          x: { time: true },
          y: { auto: true },
        },
    axes: [
      {
        stroke: axisText,
        font: '500 11px -apple-system, BlinkMacSystemFont, "SF Pro Text", system-ui, sans-serif',
        grid: { show: false },
        ticks: { show: false },
        gap: 6,
      },
      {
        scale: "y",
        side: 1,
        size: 44,
        stroke: axisText,
        font: '500 11px "SF Mono", ui-monospace, Menlo, Monaco, Consolas, monospace',
        grid: { stroke: gridColor, width: 1 },
        ticks: { show: false },
        values: (u, vals) =>
          vals.map((v) => {
            if (v === null || v === undefined || !Number.isFinite(v)) return "";
            if (isHydraulics) return `${Math.round(v)}%`;
            return Math.abs(v - Math.round(v)) < 0.05 ? `${Math.round(v)}°` : `${fmtDe(v, 1)}°`;
          }),
      },
    ],
    series: isHydraulics
      ? [
          {},
          {
            label: "Modulation (%)",
            scale: "y",
            stroke: cHeat,
            width: 2.2,
            fill: makeGrad(isDark ? "rgba(255, 159, 10, 0.20)" : "rgba(255, 149, 0, 0.16)"),
            points: { show: false },
          },
          {
            label: "Volumenstrom (l/h)",
            scale: "flow",
            stroke: cAccent,
            width: 1.8,
            points: { show: false },
          },
          {
            label: "Druck (bar)",
            scale: "p",
            stroke: cOk,
            width: 2.0,
            points: { show: false },
          },
          {
            label: "Spreizung (K)",
            scale: "y",
            stroke: cMuted,
            width: 1.5,
            dash: [4, 3],
            points: { show: false },
          },
        ]
      : [
          {},
          {
            label: "Vorlauf (°C)",
            stroke: cHeat,
            width: 2.2,
            fill: makeGrad(isDark ? "rgba(255, 159, 10, 0.22)" : "rgba(255, 149, 0, 0.16)"),
            points: { show: false },
          },
          {
            label: "Rücklauf (°C)",
            stroke: cAccent,
            width: 2.0,
            fill: makeGrad(isDark ? "rgba(64, 156, 255, 0.14)" : "rgba(0, 102, 204, 0.10)"),
            points: { show: false },
          },
          {
            label: "Warmwasser (°C)",
            stroke: cOk,
            width: 1.7,
            points: { show: false },
          },
          {
            label: "Außen (°C)",
            stroke: cMuted,
            width: 1.5,
            dash: [4, 4],
            points: { show: false },
          },
        ],
    hooks: {
      setCursor: [
        (u) => {
          if (u.cursor && u.cursor.idx !== null && u.cursor.idx !== undefined) {
            updateUplotScrubReadout(
              plotData,
              u.cursor.idx,
              u.over?.classList.contains("dragging") || false
            );
          }
        },
      ],
      draw: [
        (u) => {
          const ctx = u.ctx;
          const px = window.uPlot?.pxRatio || window.devicePixelRatio || 1;
          const fontPx = (10.5 * px).toFixed(1);
          ctx.save();
          ctx.font = `600 ${fontPx}px -apple-system, BlinkMacSystemFont, "SF Pro Text", system-ui, sans-serif`;
          ctx.lineWidth = 1.2 * px;

          const drawRefLine = (val, scaleKey, label) => {
            const scale = u.scales[scaleKey];
            if (!scale || scale.min === undefined || scale.max === undefined) return;
            if (val < scale.min || val > scale.max) return;
            const yPos = u.valToPos(val, scaleKey, true);
            if (!Number.isFinite(yPos)) return;
            if (yPos < u.bbox.top || yPos > u.bbox.top + u.bbox.height) return;

            ctx.strokeStyle = isDark ? "rgba(48, 209, 88, 0.55)" : "rgba(21, 128, 61, 0.55)";
            ctx.setLineDash([4 * px, 4 * px]);
            ctx.beginPath();
            ctx.moveTo(u.bbox.left, yPos);
            ctx.lineTo(u.bbox.left + u.bbox.width, yPos);
            ctx.stroke();

            ctx.setLineDash([]);
            ctx.fillStyle = cOk;
            const labelAbove = yPos - u.bbox.top >= 15 * px;
            ctx.textBaseline = labelAbove ? "bottom" : "top";
            ctx.fillText(
              label,
              u.bbox.left + 6 * px,
              labelAbove ? yPos - 4 * px : yPos + 4 * px
            );
          };

          if (!isHydraulics) {
            drawRefLine(55, "y", "55 °C Taupunkt");
          } else {
            drawRefLine(1.5, "p", "1,50 bar Ziel");
          }
          ctx.restore();
        },
      ],
    },
  };

  if (state.uplotInstance) {
    try {
      state.uplotInstance.destroy();
    } catch (_) {}
    state.uplotInstance = null;
  }
  container.replaceChildren();
  state.uplotInstance = new window.uPlot(opts, plotData, container);
  updateUplotScrubReadout(plotData, ts.length - 1, false);
  bindUplotTouchScrubber(state.uplotInstance, plotData);
  setupUplotResizeObserver();
}

export function renderWemEnergyArchive(energy) {
  if (!energy) return;
  state.lastEnergyData = energy;
  const wrap = document.getElementById("wem-yearly-bars");
  const tbody = document.getElementById("wem-energy-table-body");
  const badgeEl = document.getElementById("wem-datapoint-badge");
  const sumHzEl = document.getElementById("wem-sum-heizen");
  const sumWwEl = document.getElementById("wem-sum-ww");
  const sumGesEl = document.getElementById("wem-sum-gesamt");
  const scrubPeriodEl = document.getElementById("wem-scrub-period");
  const scrubValuesEl = document.getElementById("wem-scrub-values");
  const toggleWrap = document.getElementById("wem-archive-toggle-wrap");
  const toggleBtn = document.getElementById("btn-toggle-energy-archive");
  const toggleText = document.getElementById("btn-toggle-energy-archive-text");
  const toggleIcon = document.getElementById("btn-toggle-energy-archive-icon");
  const hintWrap = document.getElementById("wem-archive-hint");
  const hintText = document.getElementById("wem-archive-hint-text");

  const gran = state.energyGranularity || "month";
  const cat = state.energyCategory || "all";

  let items = [];
  if (gran === "day") {
    items = (energy.daily_pivoted || []).map((r) => ({
      period: r.datum,
      heizen: Number(r.heizung_kwh || 0),
      ww: Number(r.warmwasser_kwh || 0),
      gesamt: Number(r.gesamt_kwh || 0),
    }));
  } else if (gran === "month") {
    items = (energy.monthly_pivoted || []).map((r) => ({
      period: r.monat,
      heizen: Number(r.heizung_kwh || 0),
      ww: Number(r.warmwasser_kwh || 0),
      gesamt: Number(r.gesamt_kwh || 0),
    }));
  } else {
    items = (energy.yearly_pivoted || []).map((r) => ({
      period: r.jahr,
      heizen: Number(r.heizung_kwh || 0),
      ww: Number(r.warmwasser_kwh || 0),
      gesamt: Number(r.gesamt_kwh || 0),
    }));
  }

  const sorted = items
    .slice()
    .sort((a, b) => String(b.period || "").localeCompare(String(a.period || "")));

  const granUnit =
    gran === "day"
      ? sorted.length === 1
        ? "Tag"
        : "Tage"
      : gran === "month"
      ? sorted.length === 1
        ? "Monat"
        : "Monate"
      : sorted.length === 1
      ? "Jahr"
      : "Jahre";

  if (badgeEl) {
    if (gran === "day") {
      badgeEl.textContent = `${sorted.length} ${granUnit} erfasst (seit 24.10.)`;
    } else {
      badgeEl.textContent = `${sorted.length} ${granUnit} (2022–2026)`;
    }
  }

  let sumHz = 0;
  let sumWw = 0;
  let sumGes = 0;
  let maxVal = 1;
  sorted.forEach((d) => {
    const tot = d.gesamt || d.heizen + d.ww;
    sumHz += d.heizen;
    sumWw += d.ww;
    sumGes += tot;
    const metric = cat === "heizung" ? d.heizen : cat === "warmwasser" ? d.ww : tot;
    if (metric > maxVal) maxVal = metric;
  });

  if (sumHzEl) {
    sumHzEl.textContent = `${Math.round(sumHz).toLocaleString("de-DE")} kWh`;
  }
  if (sumWwEl) {
    sumWwEl.textContent = `${Math.round(sumWw).toLocaleString("de-DE")} kWh`;
  }
  if (sumGesEl) {
    sumGesEl.textContent = `${Math.round(sumGes).toLocaleString("de-DE")} kWh`;
  }

  const fmtKwh = (v) => {
    const num = Number(v);
    if (!Number.isFinite(num)) return "–";
    if (gran === "day") {
      if (Math.abs(num) >= 1000) {
        return num.toLocaleString("de-DE", {
          minimumFractionDigits: 1,
          maximumFractionDigits: 2,
        });
      }
      const hasHundredths = Math.abs(num * 10 - Math.round(num * 10)) > 0.001;
      return fmtDe(num, hasHundredths ? 2 : 1);
    }
    return Math.round(num).toLocaleString("de-DE");
  };

  const maxInitial = 12;
  state.energyArchiveExpanded = state.energyArchiveExpanded || {
    day: false,
    month: false,
    year: false,
  };
  const isExpanded = Boolean(state.energyArchiveExpanded[gran]);
  const displayed = isExpanded || sorted.length <= maxInitial ? sorted : sorted.slice(0, maxInitial);

  if (sorted.length > maxInitial) {
    setHidden(toggleWrap, false);
    if (toggleBtn) toggleBtn.setAttribute("aria-expanded", String(isExpanded));
    if (toggleText) {
      toggleText.textContent = isExpanded
        ? `Auf ${maxInitial} ${granUnit} reduzieren`
        : `Alle ${sorted.length} ${granUnit} anzeigen`;
    }
    if (toggleIcon) {
      toggleIcon.classList.toggle("is-expanded", isExpanded);
    }
    setHidden(hintWrap, true);
  } else {
    setHidden(toggleWrap, true);
    if (toggleBtn) toggleBtn.setAttribute("aria-expanded", "false");
    setHidden(hintWrap, false);
    if (hintText) {
      hintText.textContent =
        gran === "day"
          ? `Alle ${sorted.length} erfassten Tage angezeigt (lokale Aufzeichnung läuft seit 24.10.)`
          : gran === "year"
          ? `Alle ${sorted.length} erfassten Jahre angezeigt (2022–2026 vollständig)`
          : `Alle ${sorted.length} erfassten ${granUnit} angezeigt`;
    }
  }

  const highlightEnergyIdx = (idx) => {
    if (idx < 0 || idx >= displayed.length) return;
    const d = displayed[idx];
    const total = d.gesamt || d.heizen + d.ww;
    const wwShare = fmtDe(total > 0 ? (d.ww / total) * 100 : 0, 1);
    if (scrubPeriodEl) {
      scrubPeriodEl.textContent = d.period;
    }
    if (scrubValuesEl) {
      scrubValuesEl.innerHTML =
        `<span class="wem-val-hz">HZ ${escapeHtml(fmtKwh(d.heizen))}</span> · ` +
        `<span class="wem-val-ww">WW ${escapeHtml(fmtKwh(d.ww))}</span> · ` +
        `<strong class="wem-val-total">Σ ${escapeHtml(fmtKwh(total))} kWh</strong> (${escapeHtml(wwShare)}%)`;
    }
    if (wrap) {
      wrap.querySelectorAll("[data-energy-idx]").forEach((el) => {
        const isMatch = Number(el.getAttribute("data-energy-idx")) === idx;
        el.setAttribute("aria-pressed", String(isMatch));
        el.classList.toggle("is-selected", isMatch);
      });
    }
    if (tbody) {
      tbody.querySelectorAll("tr[data-energy-row]").forEach((tr) => {
        const isMatch = Number(tr.getAttribute("data-energy-row")) === idx;
        tr.setAttribute("aria-selected", String(isMatch));
        tr.classList.toggle("is-selected", isMatch);
      });
    }
  };

  if (wrap) {
    wrap.classList.add("energy-bar-list");
    wrap.innerHTML = displayed
      .map((d, idx) => {
        const total = d.gesamt || d.heizen + d.ww;
        const hzPct = Math.max(0, Math.min(100, Math.round((d.heizen / maxVal) * 100)));
        const wwPct = Math.max(0, Math.min(100 - hzPct, Math.round((d.ww / maxVal) * 100)));
        const singleVal =
          cat === "heizung" ? d.heizen : cat === "warmwasser" ? d.ww : total;
        const singlePct = Math.max(3, Math.round((singleVal / maxVal) * 100));

        const singleSegClass =
          cat === "warmwasser"
            ? "energy-seg-ww"
            : cat === "heizung"
            ? "energy-seg-hz"
            : "energy-seg-hz energy-seg-total";

        const barHtml =
          cat === "all"
            ? `<div class="energy-bar-track" aria-hidden="true">` +
              `<div class="energy-seg-hz" style="width: ${hzPct}%;" title="Heizung"></div>` +
              `<div class="energy-seg-ww" style="width: ${wwPct}%;" title="Warmwasser"></div>` +
              `</div>`
            : `<div class="energy-bar-track" aria-hidden="true">` +
              `<div class="${singleSegClass}" style="width: ${singlePct}%;"></div>` +
              `</div>`;

        const labelRight =
          cat === "heizung"
            ? `<strong class="wem-val-hz">Heizung: ${escapeHtml(fmtKwh(d.heizen))} kWh</strong>`
            : cat === "warmwasser"
            ? `<strong class="wem-val-ww">WW: ${escapeHtml(fmtKwh(d.ww))} kWh</strong>`
            : cat === "gesamt"
            ? `<strong class="wem-val-total">Gesamt: ${escapeHtml(fmtKwh(total))} kWh</strong>`
            : `HZ: ${escapeHtml(fmtKwh(d.heizen))} · WW: ${escapeHtml(fmtKwh(d.ww))} · <strong class="wem-val-total">${escapeHtml(fmtKwh(total))} kWh</strong>`;

        return (
          `<button type="button" data-energy-idx="${idx}" aria-pressed="false" class="energy-bar-btn">` +
          `<div class="energy-bar-top">` +
          `<strong class="energy-bar-period">${escapeHtml(d.period)}</strong>` +
          `<span class="energy-bar-summary">${labelRight}</span>` +
          `</div>` +
          `${barHtml}` +
          `</button>`
        );
      })
      .join("");

    wrap.onclick = (e) => {
      const itemEl = e.target && e.target.closest ? e.target.closest("[data-energy-idx]") : null;
      if (!itemEl) return;
      const idx = Number(itemEl.getAttribute("data-energy-idx"));
      if (!Number.isNaN(idx)) {
        highlightEnergyIdx(idx);
      }
    };
  }

  if (tbody) {
    if (!displayed.length) {
      tbody.innerHTML =
        `<tr><td colspan="5" class="wem-empty">Keine Energiedaten vorhanden</td></tr>`;
    } else {
      tbody.innerHTML = displayed
        .map((d, idx) => {
          const total = d.gesamt || d.heizen + d.ww;
          const wwShare = fmtDe(total > 0 ? (d.ww / total) * 100 : 0, 1);
          return (
            `<tr data-energy-row="${idx}" aria-selected="false" class="wem-energy-row">` +
            `<th scope="row" class="wem-energy-period">` +
            `<button type="button" data-energy-row-btn="${idx}" class="wem-energy-row-btn">${escapeHtml(d.period)}</button>` +
            `</th>` +
            `<td class="wem-val-hz">${escapeHtml(fmtKwh(d.heizen))}</td>` +
            `<td class="wem-val-ww">${escapeHtml(fmtKwh(d.ww))}</td>` +
            `<td class="wem-val-total">${escapeHtml(fmtKwh(total))}</td>` +
            `<td class="wem-val-share">${escapeHtml(wwShare)}%</td>` +
            `</tr>`
          );
        })
        .join("");

      tbody.onclick = (e) => {
        const tr = e.target && e.target.closest ? e.target.closest("tr[data-energy-row]") : null;
        if (!tr) return;
        const idx = Number(tr.getAttribute("data-energy-row"));
        if (!Number.isNaN(idx)) {
          highlightEnergyIdx(idx);
        }
      };
    }
  }

  if (displayed.length > 0) {
    highlightEnergyIdx(0);
  } else {
    if (scrubPeriodEl) scrubPeriodEl.textContent = "Keine Daten";
    if (scrubValuesEl) scrubValuesEl.textContent = "Keine Energiedaten vorhanden";
  }
}

function fmtEffComma(val, digits = 2, fallback = "–") {
  return fmtDe(val, digits, fallback);
}

function fmtEffSignedPct(val, digits = 1, fallback = "–") {
  const formatted = fmtDe(val, digits, "");
  if (!formatted) return fallback;
  const sign = Number(val) > 0 && !formatted.startsWith("-") ? "+" : "";
  return `${sign}${formatted} %`;
}

function fmtEffDateDe(isoDate) {
  const s = String(isoDate || "");
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s);
  if (!m) return s || "–";
  return `${m[3]}.${m[2]}.${m[1]}`;
}

function fmtEffShortDateDe(isoDate) {
  const s = String(isoDate || "");
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s);
  if (!m) return s;
  return `${m[3]}.${m[2]}.`;
}

function fmtEffHeiztage(count) {
  const n = Number(count || 0);
  return `${n} ${n === 1 ? "Heiztag" : "Heiztage"}`;
}

function getEffBadgeToneClass(status) {
  if (status === "normal") return "eff-badge-normal";
  if (status === "improved") return "eff-badge-improved";
  if (status === "elevated") return "eff-badge-elevated";
  return "eff-badge-neutral";
}

function getVisibleEfficiencyDays(effData) {
  const allDaily = Array.isArray(effData?.daily) ? effData.daily : [];
  const winSize = Number(state.efficiencyWindow) === 14 ? 14 : 30;
  return allDaily.slice(-winSize);
}

function buildEfficiencyMarkerMap(effData) {
  const map = new Map();
  const markers = Array.isArray(effData?.markers) ? effData.markers : [];
  markers.forEach((m) => {
    if (m && m.datum) {
      map.set(String(m.datum), m);
    }
  });
  return map;
}

export function updateEfficiencyScrubSelection(nextIdx) {
  const effData = state.lastEfficiencyData;
  if (!effData) return;
  const visibleDays = getVisibleEfficiencyDays(effData);
  if (!visibleDays.length) return;

  const clampedIdx = Math.max(0, Math.min(visibleDays.length - 1, Number(nextIdx)));
  state.efficiencySelectedIdx = clampedIdx;
  const day = visibleDays[clampedIdx];
  const markerMap = buildEfficiencyMarkerMap(effData);
  const marker = markerMap.get(String(day.datum));

  const dateEl = document.getElementById("eff-scrub-date");
  const markerEl = document.getElementById("eff-scrub-marker");
  const clampedEl = document.getElementById("eff-scrub-clamped");
  const idxEl = document.getElementById("eff-scrub-index");
  const outEl = document.getElementById("eff-scrub-outdoor");
  const kwhEl = document.getElementById("eff-scrub-kwh");

  if (dateEl) {
    dateEl.textContent = fmtEffDateDe(day.datum);
  }
  if (markerEl) {
    if (marker) {
      markerEl.textContent = marker.title || marker.short_label || "W1-Wartung";
      setHidden(markerEl, false);
    } else {
      setHidden(markerEl, true);
    }
  }
  if (clampedEl) {
    if (day.clamped === true) {
      clampedEl.textContent = "ΔT ≥ 2K begrenzt";
      setHidden(clampedEl, false);
    } else {
      setHidden(clampedEl, true);
    }
  }
  if (idxEl) {
    idxEl.textContent = `${fmtEffComma(day.index_kwh_k, 2)} kWh/K`;
  }
  if (outEl) {
    outEl.textContent = `${fmtEffComma(day.avg_outdoor_temp_c, 1)} °C`;
  }
  if (kwhEl) {
    kwhEl.textContent = `${fmtEffComma(day.heating_kwh, 1)} kWh`;
  }

  const svgEl = document.getElementById("eff-svg-chart");
  if (svgEl) {
    svgEl.querySelectorAll("rect[data-eff-bar-idx]").forEach((rect) => {
      const bIdx = Number(rect.getAttribute("data-eff-bar-idx"));
      const isSel = bIdx === clampedIdx;
      const isElev = rect.getAttribute("data-eff-elevated") === "1";
      rect.setAttribute(
        "stroke",
        isSel ? "var(--text-primary)" : isElev ? "var(--text-secondary)" : "none"
      );
      rect.setAttribute("stroke-width", isSel ? "1.8" : isElev ? "1.35" : "0");
      rect.setAttribute("opacity", isSel ? "1" : "0.92");
    });
  }
}

export function bindEfficiencyChartScrubber() {
  const surface = document.getElementById("eff-chart-surface");
  if (!surface || surface.dataset.effScrubBound === "1") return;
  surface.dataset.effScrubBound = "1";

  let isDragging = false;
  let touchStartX = 0;
  let touchStartY = 0;

  const scrubAtClientX = (clientX, targetEl) => {
    const visibleDays = getVisibleEfficiencyDays(state.lastEfficiencyData);
    if (!visibleDays.length) return;
    if (targetEl && targetEl.closest) {
      const barRect = targetEl.closest("rect[data-eff-bar-idx]");
      if (barRect && !isDragging) {
        const directIdx = Number(barRect.getAttribute("data-eff-bar-idx"));
        if (!Number.isNaN(directIdx)) {
          updateEfficiencyScrubSelection(directIdx);
          return;
        }
      }
    }
    const svgEl = document.getElementById("eff-svg-chart");
    if (!svgEl) return;
    const rect = svgEl.getBoundingClientRect();
    if (!rect.width) return;
    const padRatio = 8 / 320;
    const plotLeft = rect.left + rect.width * padRatio;
    const plotWidth = rect.width * (1 - 2 * padRatio);
    const relX = Math.max(0, Math.min(0.9999, (clientX - plotLeft) / Math.max(1, plotWidth)));
    const idx = Math.floor(relX * visibleDays.length);
    updateEfficiencyScrubSelection(idx);
  };

  surface.addEventListener("pointerdown", (e) => {
    if (e.button !== 0 && e.pointerType === "mouse") return;
    if (e.pointerType === "touch") return;
    isDragging = true;
    surface.classList.add("dragging");
    try {
      surface.setPointerCapture(e.pointerId);
    } catch (_) {}
    scrubAtClientX(e.clientX, e.target);
  });

  surface.addEventListener("pointermove", (e) => {
    if (e.pointerType === "touch") return;
    const captured =
      (surface.hasPointerCapture && surface.hasPointerCapture(e.pointerId)) || isDragging;
    if (!captured) return;
    scrubAtClientX(e.clientX, null);
  });

  const stopScrub = () => {
    if (!isDragging) return;
    isDragging = false;
    surface.classList.remove("dragging");
  };

  surface.addEventListener("pointerup", stopScrub);
  surface.addEventListener("pointercancel", stopScrub);
  surface.addEventListener("lostpointercapture", stopScrub);

  surface.addEventListener("click", (e) => {
    scrubAtClientX(e.clientX, e.target);
  });

  surface.addEventListener(
    "touchstart",
    (e) => {
      if (!e.touches || !e.touches.length) return;
      const t = e.touches[0];
      touchStartX = t.clientX;
      touchStartY = t.clientY;
      isDragging = true;
      surface.classList.add("dragging");
      scrubAtClientX(t.clientX, e.target);
    },
    { passive: true }
  );

  surface.addEventListener(
    "touchmove",
    (e) => {
      if (!e.touches || !e.touches.length) return;
      const t = e.touches[0];
      const dx = t.clientX - touchStartX;
      const dy = t.clientY - touchStartY;
      if (Math.abs(dy) > Math.abs(dx)) {
        if (isDragging) {
          isDragging = false;
          surface.classList.remove("dragging");
        }
        return;
      }
      if (e.cancelable) e.preventDefault();
      scrubAtClientX(t.clientX, null);
    },
    { passive: false }
  );

  surface.addEventListener("touchend", stopScrub, { passive: true });
  surface.addEventListener("touchcancel", stopScrub, { passive: true });

  surface.addEventListener("keydown", (e) => {
    const visibleDays = getVisibleEfficiencyDays(state.lastEfficiencyData);
    if (!visibleDays.length) return;
    const curIdx =
      state.efficiencySelectedIdx !== null && state.efficiencySelectedIdx !== undefined
        ? state.efficiencySelectedIdx
        : visibleDays.length - 1;
    if (e.key === "ArrowLeft") {
      e.preventDefault();
      updateEfficiencyScrubSelection(Math.max(0, curIdx - 1));
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      updateEfficiencyScrubSelection(Math.min(visibleDays.length - 1, curIdx + 1));
    } else if (e.key === "Home") {
      e.preventDefault();
      updateEfficiencyScrubSelection(0);
    } else if (e.key === "End") {
      e.preventDefault();
      updateEfficiencyScrubSelection(visibleDays.length - 1);
    }
  });
}

export function renderHeatingEfficiencyError() {
  const emptyEl = document.getElementById("eff-empty-state");
  const svgEl = document.getElementById("eff-svg-chart");
  if (!state.lastEfficiencyData) {
    setHidden(svgEl, true);
    if (emptyEl) {
      emptyEl.textContent = "Effizienzdaten aktuell nicht verfügbar";
      setHidden(emptyEl, false);
    }
  }
}

export function renderHeatingEfficiency(effData) {
  if (!effData) {
    renderHeatingEfficiencyError();
    return;
  }
  state.lastEfficiencyData = effData;
  const summary = effData.summary || {};

  const avg7dEl = document.getElementById("eff-avg-7d");
  const avg30dEl = document.getElementById("eff-avg-30d");
  const days7dEl = document.getElementById("eff-days-7d");
  const days30dEl = document.getElementById("eff-days-30d");
  const devPillEl = document.getElementById("eff-deviation-pill");
  const badgeEl = document.getElementById("eff-status-badge");
  const statusLblEl = document.getElementById("eff-status-label");
  const seasonSubEl = document.getElementById("eff-season-sub");

  if (avg7dEl) avg7dEl.textContent = fmtEffComma(summary.avg_7d_kwh_k, 2, "–");
  if (avg30dEl) avg30dEl.textContent = fmtEffComma(summary.avg_30d_kwh_k, 2, "–");
  if (days7dEl) days7dEl.textContent = fmtEffHeiztage(summary.days_7d);
  if (days30dEl) days30dEl.textContent = fmtEffHeiztage(summary.days_30d);

  const toneCls = getEffBadgeToneClass(summary.status);
  if (badgeEl) {
    badgeEl.className = `eff-badge ${toneCls}`;
  }
  if (statusLblEl) {
    statusLblEl.textContent = summary.status_label || "Aufbau";
  }
  if (devPillEl) {
    const hasDev = summary.deviation_pct !== null && summary.deviation_pct !== undefined;
    devPillEl.textContent = hasDev ? fmtEffSignedPct(summary.deviation_pct, 1, "–") : "–";
    const devTone = hasDev ? toneCls : "eff-badge-neutral";
    devPillEl.className = `eff-deviation-pill ${devTone}`;
  }
  if (seasonSubEl) {
    const seasonTitle = effData.season_label ? `Saison ${effData.season_label}` : "Saison";
    const seasonAvg = fmtEffComma(summary.avg_season_kwh_k, 2, "–");
    const seasonDays = fmtEffHeiztage(summary.days_season);
    seasonSubEl.textContent = `${seasonTitle}: ${seasonAvg} kWh/K · ${seasonDays}`;
  }

  // Block 2: Daily Trend SVG Chart
  const svgEl = document.getElementById("eff-svg-chart");
  const emptyEl = document.getElementById("eff-empty-state");
  const visibleDays = getVisibleEfficiencyDays(effData);
  const markerMap = buildEfficiencyMarkerMap(effData);

  if (!visibleDays.length) {
    if (svgEl) {
      svgEl.innerHTML = "<title>Täglicher Heiz-Effizienz-Index in kWh pro Kelvin</title>";
      setHidden(svgEl, true);
    }
    if (emptyEl) {
      emptyEl.textContent = "Noch keine abgeschlossenen Heiztage erfasst";
      setHidden(emptyEl, false);
    }
    const dateEl = document.getElementById("eff-scrub-date");
    const markerEl = document.getElementById("eff-scrub-marker");
    const clampedEl = document.getElementById("eff-scrub-clamped");
    const idxEl = document.getElementById("eff-scrub-index");
    const outEl = document.getElementById("eff-scrub-outdoor");
    const kwhEl = document.getElementById("eff-scrub-kwh");
    if (dateEl) dateEl.textContent = "Keine Daten";
    setHidden(markerEl, true);
    setHidden(clampedEl, true);
    if (idxEl) idxEl.textContent = "– kWh/K";
    if (outEl) outEl.textContent = "– °C";
    if (kwhEl) kwhEl.textContent = "– kWh";
  } else {
    setHidden(emptyEl, true);
    setHidden(svgEl, false);

    const selectedIdx = visibleDays.length - 1;
    state.efficiencySelectedIdx = selectedIdx;

    const padLeft = 8;
    const padRight = 8;
    const padTop = 18;
    const baseY = 116;
    const plotW = 320 - padLeft - padRight;
    const plotH = baseY - padTop;

    const rawBaseline =
      summary.avg_30d_kwh_k !== null &&
      summary.avg_30d_kwh_k !== undefined &&
      Number(summary.avg_30d_kwh_k) > 0
        ? Number(summary.avg_30d_kwh_k)
        : visibleDays.reduce((acc, d) => acc + Number(d.index_kwh_k || 0), 0) /
          visibleDays.length;
    const maxDataVal = Math.max(
      rawBaseline * 1.25,
      ...visibleDays.map((d) => Number(d.index_kwh_k || 0)),
      1.0
    );
    const maxIdx = maxDataVal * 1.08;
    const valToY = (v) =>
      baseY - Math.max(0, Math.min(1, Number(v || 0) / maxIdx)) * plotH;

    const n = visibleDays.length;
    const slotW = plotW / n;
    const barW = Math.max(4, Math.min(18, slotW * 0.72));

    const barsSvg = visibleDays
      .map((d, idx) => {
        const cx = padLeft + idx * slotW + slotW / 2;
        const x = cx - barW / 2;
        const val = Number(d.index_kwh_k || 0);
        const barH = Math.max(3, Math.min(plotH, (val / maxIdx) * plotH));
        const y = baseY - barH;
        const isElevated = rawBaseline > 0 && val > rawBaseline * 1.1;
        const isSelected = idx === selectedIdx;
        const fill = isElevated ? "var(--warn)" : "var(--accent)";
        const stroke = isSelected
          ? "var(--text-primary)"
          : isElevated
          ? "var(--text-secondary)"
          : "none";
        const strokeWidth = isSelected ? "1.8" : isElevated ? "1.35" : "0";
        const opacity = isSelected ? "1" : "0.92";
        return `<rect data-eff-bar-idx="${idx}" data-eff-date="${escapeHtml(d.datum)}" data-eff-elevated="${isElevated ? "1" : "0"}" x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${barH.toFixed(1)}" rx="2.5" fill="${fill}" stroke="${stroke}" stroke-width="${strokeWidth}" opacity="${opacity}"></rect>`;
      })
      .join("");

    const baseLineY = valToY(rawBaseline).toFixed(1);
    const baseLabelY = Math.max(11, Number(baseLineY) - 4).toFixed(1);
    const baselineSvg =
      rawBaseline > 0
        ? `<line id="eff-svg-baseline" x1="${padLeft}" y1="${baseLineY}" x2="${320 - padRight}" y2="${baseLineY}" stroke="var(--text-tertiary)" stroke-dasharray="4 3" stroke-width="1.2"></line>` +
          `<text x="${320 - padRight - 2}" y="${baseLabelY}" class="eff-svg-label eff-svg-label-end" fill="var(--text-secondary)">Ø ${fmtEffComma(rawBaseline, 2)}</text>`
        : "";

    const markersSvg = visibleDays
      .map((d, idx) => {
        const marker = markerMap.get(String(d.datum));
        if (!marker) return "";
        const cx = (padLeft + idx * slotW + slotW / 2).toFixed(1);
        const shortLbl = escapeHtml(marker.short_label || "W1");
        return (
          `<g class="eff-svg-marker" data-marker-date="${escapeHtml(d.datum)}">` +
          `<line x1="${cx}" y1="${padTop - 3}" x2="${cx}" y2="${baseY}" stroke="var(--text-primary)" stroke-dasharray="3 2" stroke-width="2.2" opacity="0.85"></line>` +
          `<line x1="${cx}" y1="${padTop - 3}" x2="${cx}" y2="${baseY}" stroke="var(--heat)" stroke-dasharray="3 2" stroke-width="1.4"></line>` +
          `<text x="${cx}" y="${padTop - 6}" class="eff-svg-marker-label" fill="var(--text-primary)">${shortLbl}</text>` +
          `</g>`
        );
      })
      .join("");

    const firstDateLbl = escapeHtml(fmtEffShortDateDe(visibleDays[0].datum));
    const lastDateLbl = escapeHtml(fmtEffShortDateDe(visibleDays[n - 1].datum));
    const axisSvg =
      `<line x1="${padLeft}" y1="${baseY}" x2="${320 - padRight}" y2="${baseY}" stroke="var(--hairline)" stroke-width="1"></line>` +
      `<text x="${padLeft}" y="130" class="eff-svg-label eff-svg-label-start" fill="var(--text-secondary)">${firstDateLbl}</text>` +
      (n > 1
        ? `<text x="${320 - padRight}" y="130" class="eff-svg-label eff-svg-label-end" fill="var(--text-secondary)">${lastDateLbl}</text>`
        : "");

    if (svgEl) {
      svgEl.innerHTML =
        `<title>Täglicher Heiz-Effizienz-Index in kWh pro Kelvin</title>` +
        axisSvg +
        barsSvg +
        baselineSvg +
        markersSvg;
    }

    bindEfficiencyChartScrubber();
    updateEfficiencyScrubSelection(selectedIdx);
  }

  // Block 3: Monthly Table
  const tbodyEl = document.getElementById("eff-month-table-body");
  if (tbodyEl) {
    const months = Array.isArray(effData.months) ? effData.months : [];
    if (!months.length) {
      tbodyEl.innerHTML = `<tr><td colspan="6" class="eff-td eff-muted eff-td-empty">Noch keine Monatswerte verfügbar</td></tr>`;
    } else {
      tbodyEl.innerHTML = months
        .map((m) => {
          const hasTrend = m.trend_pct !== null && m.trend_pct !== undefined;
          const trendVal = hasTrend ? Number(m.trend_pct) : null;
          const trendText = hasTrend ? fmtEffSignedPct(trendVal, 1, "–") : "–";
          const trendTone = !hasTrend
            ? "eff-badge-neutral"
            : trendVal > 10.0
            ? "eff-badge-elevated"
            : trendVal < -10.0
            ? "eff-badge-improved"
            : "eff-badge-normal";
          const monthKey = escapeHtml(m.monat || "");
          const monthTitle = escapeHtml(m.label || m.monat || "");
          return (
            `<tr data-eff-month="${monthKey}">` +
            `<th scope="row" class="eff-td eff-th-row" title="${monthTitle}">${monthKey}</th>` +
            `<td class="eff-td eff-td-num">${escapeHtml(String(m.heating_days ?? 0))}</td>` +
            `<td class="eff-td eff-td-num">${fmtEffComma(m.avg_outdoor_temp_c, 1)} °C</td>` +
            `<td class="eff-td eff-td-num">${fmtEffComma(m.heating_kwh, 1)} kWh</td>` +
            `<td class="eff-td eff-td-num eff-td-index">${fmtEffComma(m.avg_index_kwh_k, 2)}</td>` +
            `<td class="eff-td eff-td-num"><span class="eff-trend-pill ${trendTone}">${trendText}</span></td>` +
            `</tr>`
          );
        })
        .join("");
    }
  }
}

export async function fetchAndRenderAnalytics(opts = {}) {
  const historyOnly =
    Boolean(opts && opts.historyOnly) &&
    Boolean(state.lastEnergyData) &&
    Boolean(state.lastEfficiencyData);

  if (historyOnly) {
    try {
      const histResp = await fetch(
        `/api/history?range=${encodeURIComponent(state.historyRange)}`
      );
      if (histResp.ok) {
        const hist = await histResp.json();
        state.lastHistoryData = hist;
        renderUplotChart(hist);
      }
    } catch (err) {
      console.error("Analytics history fetch error:", err);
    }
    return;
  }

  const [histResult, energyResult, effResult] = await Promise.allSettled([
    fetch(`/api/history?range=${encodeURIComponent(state.historyRange)}`),
    fetch("/api/energy"),
    fetch("/api/efficiency"),
  ]);

  if (histResult.status === "fulfilled" && histResult.value.ok) {
    try {
      const hist = await histResult.value.json();
      state.lastHistoryData = hist;
      renderUplotChart(hist);
    } catch (err) {
      console.error("Analytics history parse error:", err);
      if (state.lastHistoryData) renderUplotChart(state.lastHistoryData);
    }
  } else if (state.lastHistoryData) {
    renderUplotChart(state.lastHistoryData);
  }

  if (energyResult.status === "fulfilled" && energyResult.value.ok) {
    try {
      const energy = await energyResult.value.json();
      state.lastEnergyData = energy;
      renderWemEnergyArchive(energy);
    } catch (err) {
      console.error("Analytics energy parse error:", err);
    }
  }

  if (effResult.status === "fulfilled" && effResult.value.ok) {
    try {
      const effData = await effResult.value.json();
      state.lastEfficiencyData = effData;
      renderHeatingEfficiency(effData);
    } catch (err) {
      console.error("Analytics efficiency parse error:", err);
      renderHeatingEfficiencyError();
    }
  } else {
    renderHeatingEfficiencyError();
  }
}
