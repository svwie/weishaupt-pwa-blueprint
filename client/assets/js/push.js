/* Web-Push Subscription & Test Trigger Helpers. */

import { getAuthHeaders, showToast } from "./state.js?v=37";

const SW_READY_TIMEOUT_MS = 3500;

function urlBase64ToUint8Array(base64String) {
  const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
  const rawData = window.atob(base64);
  const outputArray = new Uint8Array(rawData.length);
  for (let i = 0; i < rawData.length; ++i) {
    outputArray[i] = rawData.charCodeAt(i);
  }
  return outputArray;
}

function isIosDevice() {
  if (typeof navigator === "undefined") return false;
  const ua = navigator.userAgent || "";
  const platform = navigator.platform || "";
  const touchPoints = Number(navigator.maxTouchPoints || 0);
  return /iPhone|iPad|iPod/i.test(ua) || (platform === "MacIntel" && touchPoints > 1);
}

function isStandalonePwa() {
  if (typeof window === "undefined") return false;
  const byNavigator = typeof navigator !== "undefined" && navigator.standalone === true;
  const byMedia =
    typeof window.matchMedia === "function" &&
    window.matchMedia("(display-mode: standalone)").matches;
  return Boolean(byNavigator || byMedia);
}

function requiresHomeScreenInstall() {
  return (
    typeof window !== "undefined" &&
    window.isSecureContext !== false &&
    isIosDevice() &&
    !isStandalonePwa()
  );
}

function hasPushApis() {
  return (
    typeof window !== "undefined" &&
    window.isSecureContext !== false &&
    "serviceWorker" in navigator &&
    "PushManager" in window &&
    "Notification" in window
  );
}

async function getServiceWorkerRegistration() {
  return Promise.race([
    navigator.serviceWorker.ready,
    new Promise((_, reject) =>
      setTimeout(() => reject(new Error("SW ready timeout")), SW_READY_TIMEOUT_MS)
    ),
  ]);
}

function applyPushUI({
  badgeVariant,
  badgeText,
  buttonVariant,
  buttonText,
  buttonDisabled,
  showTest,
}) {
  const badge = document.getElementById("push-status-badge");
  const subBtn = document.getElementById("btn-push-subscribe");
  const testBtn = document.getElementById("btn-push-test");

  if (badge) {
    badge.className = `pill ${badgeVariant}`;
    badge.textContent = badgeText;
  }
  if (subBtn) {
    subBtn.className = `btn ${buttonVariant}`;
    subBtn.disabled = Boolean(buttonDisabled);
    subBtn.textContent = buttonText;
  }
  if (testBtn) {
    testBtn.className = showTest ? "btn-tint" : "btn-tint is-hidden";
    testBtn.hidden = !showTest;
  }
}

function getOrCreateDeviceId() {
  try {
    let deviceId = localStorage.getItem("WTC_DEVICE_ID");
    if (!deviceId) {
      deviceId = (crypto.randomUUID && crypto.randomUUID()) || `dev-${Date.now()}`;
      localStorage.setItem("WTC_DEVICE_ID", deviceId);
    }
    return deviceId;
  } catch (_) {
    return (
      (typeof crypto !== "undefined" && crypto.randomUUID && crypto.randomUUID()) ||
      `dev-${Date.now()}`
    );
  }
}

export async function updatePushStatusUI() {
  if (
    !document.getElementById("push-status-badge") &&
    !document.getElementById("btn-push-subscribe") &&
    !document.getElementById("btn-push-test")
  ) {
    return;
  }

  if (requiresHomeScreenInstall()) {
    applyPushUI({
      badgeVariant: "pill-neutral",
      badgeText: "Home-Screen nötig",
      buttonVariant: "btn-secondary",
      buttonText: "Als Home-Screen-App öffnen für Push",
      buttonDisabled: true,
      showTest: false,
    });
    return;
  }

  if (!hasPushApis()) {
    applyPushUI({
      badgeVariant: "pill-neutral",
      badgeText: "Nicht unterstützt",
      buttonVariant: "btn-secondary",
      buttonText: "Web-Push im Browser nicht unterstützt",
      buttonDisabled: true,
      showTest: false,
    });
    return;
  }

  if (Notification.permission === "denied") {
    applyPushUI({
      badgeVariant: "pill-neutral",
      badgeText: "Berechtigung verweigert",
      buttonVariant: "btn-secondary",
      buttonText: "Benachrichtigungen im Browser blockiert",
      buttonDisabled: true,
      showTest: false,
    });
    return;
  }

  try {
    const reg = await getServiceWorkerRegistration();
    const sub = await reg.pushManager.getSubscription();
    if (sub && Notification.permission === "granted") {
      applyPushUI({
        badgeVariant: "pill-ok",
        badgeText: "Push Aktiv",
        buttonVariant: "btn-secondary",
        buttonText: "Push aktiv (Abo erneuern)",
        buttonDisabled: false,
        showTest: true,
      });
    } else {
      applyPushUI({
        badgeVariant: "pill-warn",
        badgeText: "Nicht aktiviert",
        buttonVariant: "btn-primary",
        buttonText: "Push-Benachrichtigungen aktivieren",
        buttonDisabled: false,
        showTest: false,
      });
    }
  } catch (e) {
    console.warn("Could not check push status:", e);
    applyPushUI({
      badgeVariant: "pill-neutral",
      badgeText: "Nicht verfügbar",
      buttonVariant: "btn-secondary",
      buttonText: "Push-Status nicht verfügbar",
      buttonDisabled: true,
      showTest: false,
    });
  }
}

export async function subscribeToPush() {
  if (!hasPushApis() || requiresHomeScreenInstall()) {
    await updatePushStatusUI();
    return;
  }
  const subBtn = document.getElementById("btn-push-subscribe");
  if (subBtn) subBtn.disabled = true;
  try {
    const perm = await Notification.requestPermission();
    if (perm !== "granted") {
      showToast("Push-Berechtigung im Browser nicht erteilt", true);
      return;
    }
    const reg = await getServiceWorkerRegistration();
    const keyRes = await fetch("/api/push/vapid-public-key", { headers: getAuthHeaders(false) });
    if (!keyRes.ok) throw new Error("Could not fetch VAPID key");
    const { publicKey } = await keyRes.json();
    if (!publicKey) throw new Error("Missing VAPID public key");
    const sub = await reg.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: urlBase64ToUint8Array(publicKey),
    });
    const deviceId = getOrCreateDeviceId();
    const saveRes = await fetch("/api/push/subscribe", {
      method: "POST",
      headers: getAuthHeaders(false, true),
      body: JSON.stringify({
        device_id: deviceId,
        subscription: sub.toJSON(),
      }),
    });
    if (saveRes.ok) {
      showToast("Web-Push erfolgreich scharfgeschaltet ✓");
    } else {
      showToast("Fehler beim Speichern der Push-Subscription", true);
    }
  } catch (err) {
    console.error("Push subscription failed:", err);
    showToast("Push-Aktivierung fehlgeschlagen", true);
  } finally {
    await updatePushStatusUI();
  }
}

export async function sendTestPush() {
  const testBtn = document.getElementById("btn-push-test");
  if (testBtn) testBtn.disabled = true;
  try {
    let deviceId = null;
    try {
      deviceId = localStorage.getItem("WTC_DEVICE_ID");
    } catch (_) {}
    const res = await fetch("/api/push/test", {
      method: "POST",
      headers: getAuthHeaders(false, true),
      body: JSON.stringify({ device_id: deviceId }),
    });
    if (res.ok) {
      const data = await res.json();
      showToast(`Test-Push versendet (${data.sent_count ?? 1} Gerät(e))`);
    } else {
      showToast("Test-Push fehlgeschlagen", true);
    }
  } catch (err) {
    console.error("Test push failed:", err);
    showToast("Test-Push fehlgeschlagen", true);
  } finally {
    if (testBtn) testBtn.disabled = false;
  }
}
