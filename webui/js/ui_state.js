// Debounced UI state persistence backed by GET/PUT/DELETE /api/ui-state (workspace/ui_state.json)
// plus a lightweight localStorage mirror strictly for zero-flicker paint of theme and active tab.

import { api } from "./api.js?v=20261227";

const SAVE_DEBOUNCE_MS = 350;
const LS_THEME_KEY = "autoclipper_theme";
const LS_VIEW_KEY = "autoclipper_active_view";
const VALID_VIEWS = new Set(["pipeline", "review", "clips", "publish", "settings"]);

let currentState = {};
let hydrating = true;
let saveTimer = null;
let dirty = false;

export function setHydrating(flag) {
  hydrating = Boolean(flag);
}

export function isHydrating() {
  return hydrating;
}

export function getUiState() {
  return { ...currentState };
}

export function mirrorQuickPrefs(partial = {}) {
  try {
    if (partial.theme === "light" || partial.theme === "dark") {
      localStorage.setItem(LS_THEME_KEY, partial.theme);
    }
    if (typeof partial.active_view === "string" && VALID_VIEWS.has(partial.active_view)) {
      localStorage.setItem(LS_VIEW_KEY, partial.active_view);
    }
  } catch {
    // ignore storage restrictions
  }
}

export function clearQuickPrefsMirror() {
  try {
    localStorage.removeItem(LS_THEME_KEY);
    localStorage.removeItem(LS_VIEW_KEY);
  } catch {
    // ignore storage restrictions
  }
}

export async function fetchUiState() {
  try {
    const data = await api("/api/ui-state");
    if (data && typeof data === "object" && !Array.isArray(data)) {
      currentState = { ...data };
      return { ...currentState };
    }
  } catch {
    // fall back cleanly to defaults if state endpoint fails
  }
  currentState = {};
  return {};
}

async function persistNow(useKeepalive = false) {
  if (saveTimer) {
    window.clearTimeout(saveTimer);
    saveTimer = null;
  }
  if (!dirty) return;
  dirty = false;
  const snapshot = { ...currentState };
  try {
    if (useKeepalive) {
      fetch("/api/ui-state", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(snapshot),
        keepalive: true,
      }).catch(() => {});
      return;
    }
    const res = await api("/api/ui-state", { method: "PUT", body: snapshot });
    if (res && res.state && typeof res.state === "object") {
      // Keep any newer keys modified while request was in flight
      currentState = { ...res.state, ...currentState };
    }
  } catch {
    // non-fatal; next interaction will retry
  }
}

export function updateUiState(patch, { immediate = false } = {}) {
  if (hydrating || !patch || typeof patch !== "object") return;
  currentState = { ...currentState, ...patch };
  mirrorQuickPrefs(patch);
  dirty = true;

  if (saveTimer) {
    window.clearTimeout(saveTimer);
    saveTimer = null;
  }
  if (immediate) {
    void persistNow(false);
    return;
  }
  saveTimer = window.setTimeout(() => {
    saveTimer = null;
    void persistNow(false);
  }, SAVE_DEBOUNCE_MS);
}

export async function pruneUiStateKeys(keys) {
  if (!Array.isArray(keys) || !keys.length) return;
  let removedAny = false;
  for (const k of keys) {
    if (Object.prototype.hasOwnProperty.call(currentState, k)) {
      delete currentState[k];
      removedAny = true;
    }
  }
  if (!removedAny) return;
  dirty = true;
  await persistNow(false);
}

export async function resetUiState() {
  if (saveTimer) {
    window.clearTimeout(saveTimer);
    saveTimer = null;
  }
  dirty = false;
  currentState = {};
  clearQuickPrefsMirror();
  await api("/api/ui-state", { method: "DELETE" });
}

window.addEventListener("pagehide", () => {
  if (dirty) void persistNow(true);
});

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden" && dirty) {
    void persistNow(true);
  }
});
