/* Theme Manager (Precision Thermal WEM Dark / Light / System). */

import { showToast, state } from "./state.js?v=37";

const THEME_COLOR_DARK = "#1c1c1e";
const THEME_COLOR_LIGHT = "#f2f2f7";

const themeListeners = new Set();
const chartRendererWrappers = new WeakMap();

let globalListenersBound = false;
let choiceDelegationBound = false;

function normalizeTheme(value) {
  return value === "dark" || value === "light" ? value : "system";
}

function prefersSystemDark() {
  return Boolean(
    typeof window !== "undefined" &&
      window.matchMedia &&
      window.matchMedia("(prefers-color-scheme: dark)").matches
  );
}

/**
 * Register a listener invoked on every theme change or OS color-scheme update.
 * Listeners receive `(resolvedTheme, lastHistoryData)` and run even before history loads.
 * Deduplicated via `Set`; returns an unsubscribe function.
 */
export function registerThemeListener(fn) {
  if (typeof fn !== "function") return () => {};
  themeListeners.add(fn);
  return () => {
    themeListeners.delete(fn);
  };
}

/**
 * Compatibility alias for chart renderers expecting `state.lastHistoryData`
 * (e.g. `renderUplotChart(data)`). Delegates to `registerThemeListener`.
 */
export function registerThemeChartRenderer(fn) {
  if (typeof fn !== "function") return () => {};
  let wrapper = chartRendererWrappers.get(fn);
  if (!wrapper) {
    wrapper = () => {
      if (state.lastHistoryData) {
        fn(state.lastHistoryData);
      }
    };
    chartRendererWrappers.set(fn, wrapper);
  }
  return registerThemeListener(wrapper);
}

export function getResolvedTheme() {
  const normalized = normalizeTheme(state.theme);
  if (normalized === "dark") return "dark";
  if (normalized === "light") return "light";
  return prefersSystemDark() ? "dark" : "light";
}

function syncThemeIconVisibility(icon, isVisible) {
  if (!icon) return;
  const hide = !isVisible;
  icon.hidden = hide;
  icon.classList.toggle("is-hidden", hide);
}

function syncThemeChoiceControls(normalizedTheme) {
  if (typeof document === "undefined") return;
  document.querySelectorAll("[data-theme-choice]").forEach((btn) => {
    const choice = btn.getAttribute("data-theme-choice");
    const isActive = choice === normalizedTheme;
    btn.setAttribute("aria-pressed", String(isActive));
    btn.classList.toggle("is-active", isActive);
  });

  const systemHint = document.getElementById("theme-system-hint");
  if (systemHint) {
    const osLabel = prefersSystemDark() ? "Dunkel" : "Hell";
    if (normalizedTheme === "system") {
      systemHint.textContent = `System (${osLabel})`;
    } else if (normalizedTheme === "dark") {
      systemHint.textContent = "Dunkel (Manuell)";
    } else {
      systemHint.textContent = "Hell (Manuell)";
    }
  }
}

function syncLegacyToggleButton(normalizedTheme, resolved) {
  if (typeof document === "undefined") return;
  const iconAuto = document.getElementById("theme-icon-auto");
  const iconDark = document.getElementById("theme-icon-dark");
  const iconLight = document.getElementById("theme-icon-light");
  const toggleBtn = document.getElementById("btn-theme-toggle");

  syncThemeIconVisibility(iconAuto, normalizedTheme === "system");
  syncThemeIconVisibility(iconDark, normalizedTheme === "dark");
  syncThemeIconVisibility(iconLight, normalizedTheme === "light");

  if (toggleBtn) {
    const nextTitle =
      normalizedTheme === "system"
        ? `Design: System (aktuell ${resolved === "dark" ? "Dunkel" : "Hell"}, tippen für Dunkel)`
        : normalizedTheme === "dark"
        ? "Design: Dunkel (Precision Thermal WEM Dark, tippen für Hell)"
        : "Design: Hell (Apple Style, tippen für System)";
    toggleBtn.title = nextTitle;
    toggleBtn.setAttribute("aria-label", nextTitle);
  }
}

function notifyThemeListeners(resolved) {
  for (const listener of themeListeners) {
    try {
      if (listener.name === "renderUplotChart") {
        if (state.lastHistoryData) {
          listener(state.lastHistoryData);
        }
      } else {
        listener(resolved, state.lastHistoryData);
      }
    } catch (err) {
      console.error("Theme listener error:", err);
    }
  }
}

export function applyTheme(targetTheme, notify = false, { persist = true } = {}) {
  const normalized = normalizeTheme(targetTheme);
  state.theme = normalized;

  if (persist) {
    try {
      if (normalized === "system") {
        localStorage.removeItem("pwa_theme");
      } else {
        localStorage.setItem("pwa_theme", normalized);
      }
    } catch (_) {}
  }

  const resolved = getResolvedTheme();
  if (typeof document !== "undefined") {
    const root = document.documentElement;
    if (root) {
      root.dataset.theme = resolved;
      if (resolved === "dark") {
        root.classList.remove("light");
        root.classList.add("dark");
      } else {
        root.classList.remove("dark");
        root.classList.add("light");
      }
    }

    const colorSchemeMeta = document.querySelector('meta[name="color-scheme"]');
    if (colorSchemeMeta) {
      colorSchemeMeta.setAttribute("content", normalized === "system" ? "light dark" : normalized);
    }

    const themeColor = resolved === "dark" ? THEME_COLOR_DARK : THEME_COLOR_LIGHT;
    document.querySelectorAll('meta[name="theme-color"]').forEach((meta) => {
      const media = meta.media || meta.getAttribute("media") || "";
      if (normalized === "system" && media.includes("dark")) {
        meta.setAttribute("content", THEME_COLOR_DARK);
      } else if (normalized === "system" && media.includes("light")) {
        meta.setAttribute("content", THEME_COLOR_LIGHT);
      } else {
        meta.setAttribute("content", themeColor);
      }
    });

    const statusBarMeta = document.querySelector('meta[name="apple-mobile-web-app-status-bar-style"]');
    if (statusBarMeta) {
      statusBarMeta.setAttribute("content", "black-translucent");
    }

    syncThemeChoiceControls(normalized);
    syncLegacyToggleButton(normalized, resolved);
  }

  notifyThemeListeners(resolved);

  if (notify) {
    const msg =
      normalized === "dark"
        ? "Design: Precision Thermal WEM Dark aktiviert"
        : normalized === "light"
        ? "Design: Hell (Apple Style) aktiviert"
        : `Design: Systemvorgabe (${resolved === "dark" ? "Dunkel" : "Hell"})`;
    showToast(msg, false);
  }
}

export function toggleNextTheme() {
  const current = normalizeTheme(state.theme);
  let nextTheme = "system";
  if (current === "system") {
    nextTheme = "dark";
  } else if (current === "dark") {
    nextTheme = "light";
  } else {
    nextTheme = "system";
  }
  applyTheme(nextTheme, true);
}

function ensureGlobalThemeListeners() {
  if (globalListenersBound || typeof window === "undefined") return;
  globalListenersBound = true;

  window.addEventListener("storage", (e) => {
    try {
      if (e.storageArea && e.storageArea !== window.localStorage) return;
    } catch (_) {}
    if (e.key !== "pwa_theme" && e.key !== null) return;
    let raw = e.newValue;
    if (e.key === null) {
      try {
        raw = localStorage.getItem("pwa_theme");
      } catch (_) {
        raw = null;
      }
    }
    applyTheme(normalizeTheme(raw), false, { persist: false });
  });

  if (window.matchMedia) {
    const mql = window.matchMedia("(prefers-color-scheme: dark)");
    const handleOsThemeChange = () => {
      if (normalizeTheme(state.theme) === "system") {
        applyTheme("system", false, { persist: false });
      }
    };
    if (typeof mql.addEventListener === "function") {
      mql.addEventListener("change", handleOsThemeChange);
    } else if (typeof mql.addListener === "function") {
      mql.addListener(handleOsThemeChange);
    }
  }
}

function ensureChoiceDelegation() {
  if (choiceDelegationBound || typeof document === "undefined") return;
  choiceDelegationBound = true;

  document.addEventListener("click", (e) => {
    const btn =
      e.target && e.target.closest ? e.target.closest("[data-theme-choice]") : null;
    if (!btn || btn.disabled || btn.getAttribute("aria-disabled") === "true") return;
    const rawChoice = btn.getAttribute("data-theme-choice");
    if (rawChoice !== "system" && rawChoice !== "dark" && rawChoice !== "light") return;
    const changed = normalizeTheme(state.theme) !== rawChoice;
    applyTheme(rawChoice, changed);
  });
}

/**
 * Bind UI controls in `#diag-appearance-card` (`[data-theme-choice]` segmented buttons
 * & `#btn-theme-toggle`), synchronize initial state, and ensure global `storage` /
 * OS `prefers-color-scheme` listeners are attached. Safe to call repeatedly.
 */
export function initTheme() {
  ensureGlobalThemeListeners();
  ensureChoiceDelegation();

  if (typeof document === "undefined") return;
  const normalized = normalizeTheme(state.theme);
  syncThemeChoiceControls(normalized);
  syncLegacyToggleButton(normalized, getResolvedTheme());

  const toggleBtn = document.getElementById("btn-theme-toggle");
  if (toggleBtn && toggleBtn.dataset.themeBound !== "true") {
    toggleBtn.dataset.themeBound = "true";
    toggleBtn.addEventListener("click", () => toggleNextTheme());
  }
}

ensureGlobalThemeListeners();
ensureChoiceDelegation();
