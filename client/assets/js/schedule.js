/* Zeitprogramm schedule renderer (derived from telemetry; read-only). */

import { fmtDe, state } from "./state.js?v=37";

export const SCHED_LEVELS = {
  komfort: "Komfort",
  normal: "Normal",
  absenk: "Absenk",
  manual: "Manuell",
};

const _boundSchedTabs = new WeakSet();
let activeFetchSeq = 0;

function schedEl(tag, cls, text) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text !== undefined) el.textContent = text;
  return el;
}

function formatTemp(val) {
  const formatted = fmtDe(val, 1, "");
  return formatted ? `${formatted} °C` : "";
}

function schedBar(segments, nowMin) {
  const bar = schedEl("div", "sched-bar");
  (segments || []).forEach((seg) => {
    if (!seg) return;
    const startMin = Number(seg.start_min);
    const endMin = Number(seg.end_min);
    if (!Number.isFinite(startMin) || !Number.isFinite(endMin) || endMin <= startMin) return;
    const width = Math.max(0, Math.min(100, ((endMin - startMin) / 1440) * 100));
    const levelCls = Object.hasOwn(SCHED_LEVELS, seg.level) ? `lv-${seg.level}` : "";
    const el = schedEl(
      "div",
      levelCls ? `sched-seg ${levelCls}` : "sched-seg",
      width > 14 ? seg.start : ""
    );
    el.style.width = `${width}%`;
    const levelLabel = SCHED_LEVELS[seg.level] || seg.level || "";
    el.title = `${seg.start}–${seg.end} ${levelLabel}`.trim();
    bar.appendChild(el);
  });
  if (nowMin !== null && Number.isFinite(nowMin)) {
    const clampedMin = Math.max(0, Math.min(1440, nowMin));
    const now = schedEl("div", "sched-now");
    now.setAttribute("aria-hidden", "true");
    now.style.left = `${(clampedMin / 1440) * 100}%`;
    bar.appendChild(now);
  }
  return bar;
}

export function renderSchedule(data) {
  const week = document.getElementById("sched-week");
  const next = document.getElementById("sched-next");
  const legend = document.getElementById("sched-legend");
  const sub = document.getElementById("sched-subtitle");
  if (!week || !data || !data.today || !Array.isArray(data.days)) return;

  week.replaceChildren();
  week.classList.add("sched-list");

  const nowParts = String(data.today.now || "").split(":");
  const nh = Number(nowParts[0]);
  const nm = Number(nowParts[1]);
  const nowMin =
    nowParts.length === 2 && Number.isFinite(nh) && Number.isFinite(nm) ? nh * 60 + nm : null;
  const rawWd = Number(data.today.weekday);
  const todayWd = Number.isInteger(rawWd) && rawWd >= 0 && rawWd < 7 ? rawWd : 0;

  let hasManual = false;
  // Start the week view with today so the most relevant row is on top
  for (let i = 0; i < 7; i++) {
    const day = data.days[(todayWd + i) % 7];
    if (!day) continue;
    const isToday = i === 0;
    const segs = isToday && data.today.deviates ? data.today.segments : day.segments;
    if (Array.isArray(segs) && segs.some((seg) => seg && seg.level === "manual")) {
      hasManual = true;
    }
    const row = schedEl("div", "sched-row");
    if (isToday) row.classList.add("is-today");
    if (day.source === "assumed" || day.source === "none") row.classList.add("is-assumed");
    row.appendChild(schedEl("span", "sched-day", isToday ? "Heute" : day.label || ""));
    row.appendChild(schedBar(segs, isToday ? nowMin : null));
    week.appendChild(row);
  }

  if (!week.parentElement?.querySelector(":scope > .sched-scale")) {
    const scale = schedEl("div", "sched-scale");
    scale.setAttribute("aria-hidden", "true");
    scale.appendChild(schedEl("span", ""));
    const ticks = schedEl("span", "sched-scale-ticks");
    ["0", "6", "12", "18", "24"].forEach((t) => ticks.appendChild(schedEl("span", "", t)));
    scale.appendChild(ticks);
    week.appendChild(scale);
  }

  if (next) {
    next.replaceChildren();
    if (data.next_switch) {
      const sp = (data.setpoints || {})[data.next_switch.level];
      const spText = formatTemp(sp);
      const today = data.next_switch.date === data.today.date;
      const [sy, sm, sd] = String(data.next_switch.date || "").split("-").map(Number);
      const switchDate =
        sy && sm && sd ? new Date(sy, sm - 1, sd) : new Date(data.next_switch.date);
      const dayStr = today
        ? "heute"
        : Number.isNaN(switchDate.getTime())
          ? String(data.next_switch.date || "")
          : switchDate.toLocaleDateString("de-DE", { weekday: "short" });
      const levelLabel = SCHED_LEVELS[data.next_switch.level] || data.next_switch.level || "";
      next.append("Nächste Umschaltung: ");
      next.appendChild(
        schedEl(
          "strong",
          "",
          `${dayStr} ${data.next_switch.time} → ${levelLabel}${spText ? ` (${spText})` : ""}`
        )
      );
    } else {
      next.textContent = "Noch zu wenige Messdaten für eine Vorhersage.";
    }
    const changed = data.days.filter((d) => d && d.changed);
    if (changed.length) {
      next.appendChild(
        schedEl(
          "div",
          "sched-note",
          `Geändertes Programm erkannt (${changed.map((d) => d.label).join(", ")}) – übernommen.`
        )
      );
    }
    if (data.today.deviates) {
      next.appendChild(
        schedEl(
          "div",
          "sched-note",
          "Heute weicht der Betrieb vom Zeitprogramm ab (z. B. manuelle Betriebsart)."
        )
      );
    }
  }

  if (legend) {
    legend.replaceChildren();
    Object.entries(SCHED_LEVELS).forEach(([lv, label]) => {
      if ((lv === "manual" && !hasManual) || (data.circuit === "ww" && lv === "komfort")) return;
      const item = schedEl("span", "");
      const swatch = schedEl("i", `sched-seg lv-${lv}`);
      swatch.setAttribute("aria-hidden", "true");
      item.appendChild(swatch);
      const sp = (data.setpoints || {})[lv];
      const spText = formatTemp(sp);
      item.append(`${label}${spText ? ` ${spText}` : ""}`);
      legend.appendChild(item);
    });
  }

  if (sub) {
    const observed = data.days.filter((d) => d && d.source === "observed").length;
    sub.textContent = `Aus Messdaten abgeleitet · ${observed}/7 Tage beobachtet`;
  }
}

export async function fetchSchedule() {
  const seq = ++activeFetchSeq;
  try {
    const circuit = encodeURIComponent(state.schedCircuit || "hk1");
    const resp = await fetch(`/api/schedule?circuit=${circuit}`);
    if (!resp.ok || seq !== activeFetchSeq) return;
    const data = await resp.json();
    if (seq !== activeFetchSeq) return;
    renderSchedule(data);
  } catch (err) {
    console.error("Schedule fetch error:", err);
  }
}

export function initScheduleTabs() {
  const schedTabs = Array.from(document.querySelectorAll(".sched-tab"));
  if (!schedTabs.length) return;

  function activateSchedTab(btn, shouldFocus = false) {
    const circuit = btn.getAttribute("data-circuit");
    if (!circuit) return;
    state.schedCircuit = circuit;
    const weekPanel = document.getElementById("sched-week");
    schedTabs.forEach((b) => {
      const isSel = b === btn;
      b.setAttribute("aria-selected", String(isSel));
      b.setAttribute("tabindex", isSel ? "0" : "-1");
      b.classList.toggle("is-active", isSel);
    });
    if (weekPanel && btn.id) {
      weekPanel.setAttribute("aria-labelledby", btn.id);
    }
    if (shouldFocus) btn.focus();
    fetchSchedule();
  }

  schedTabs.forEach((btn, idx) => {
    if (_boundSchedTabs.has(btn)) return;
    _boundSchedTabs.add(btn);
    btn.addEventListener("click", () => activateSchedTab(btn, false));
    btn.addEventListener("keydown", (e) => {
      let nextIdx = null;
      if (e.key === "ArrowRight") nextIdx = (idx + 1) % schedTabs.length;
      else if (e.key === "ArrowLeft") nextIdx = (idx - 1 + schedTabs.length) % schedTabs.length;
      else if (e.key === "Home") nextIdx = 0;
      else if (e.key === "End") nextIdx = schedTabs.length - 1;
      if (nextIdx !== null) {
        e.preventDefault();
        activateSchedTab(schedTabs[nextIdx], true);
      }
    });
  });
}
