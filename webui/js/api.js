// Core API client, formatting helpers, non-blocking toasts, and inline confirmations.

export const $ = (id) => document.getElementById(id);

export async function api(url, opts = {}) {
  const init = {
    method: opts.method || "GET",
    headers: { ...(opts.headers || {}) },
  };
  if (opts.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(opts.body);
  }
  const resp = await fetch(url, init);
  if (!resp.ok) {
    let detail = `${resp.status} ${resp.statusText}`;
    try {
      const payload = await resp.json();
      if (payload && payload.detail) {
        detail = typeof payload.detail === "string" ? payload.detail : JSON.stringify(payload.detail);
      }
    } catch {
      // ignore non-json error body
    }
    throw new Error(detail);
  }
  const ctype = resp.headers.get("content-type") || "";
  if (ctype.includes("application/json")) {
    return resp.json();
  }
  return resp;
}

export function toast(message, kind = "info", durationMs = 3400) {
  const stack = $("toast-stack");
  if (!stack) return;
  const el = document.createElement("div");
  el.className = `toast${kind === "ok" ? " is-ok" : kind === "err" ? " is-err" : ""}`;
  el.textContent = message;
  stack.appendChild(el);
  window.setTimeout(() => {
    el.remove();
  }, durationMs);
}

export function formatBytes(bytes) {
  const n = Number(bytes || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function formatClock(sec) {
  const s = Math.max(0, Number(sec || 0));
  const hrs = Math.floor(s / 3600);
  const mins = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  const pad2 = (v) => String(v).padStart(2, "0");
  return `${pad2(hrs)}:${pad2(mins)}:${rem.toFixed(2).padStart(5, "0")}`;
}

export function bgrToHex(bgr) {
  const clean = String(bgr || "FFFFFF").replace(/^#/, "").trim().toUpperCase();
  if (!/^[0-9A-F]{6}$/.test(clean)) return "#FFFFFF";
  const b = clean.slice(0, 2);
  const g = clean.slice(2, 4);
  const r = clean.slice(4, 6);
  return `#${r}${g}${b}`;
}

export function hexToBgr(hex) {
  const clean = String(hex || "#ffffff").replace(/^#/, "").trim().toUpperCase();
  if (!/^[0-9A-F]{6}$/.test(clean)) return "FFFFFF";
  const r = clean.slice(0, 2);
  const g = clean.slice(2, 4);
  const b = clean.slice(4, 6);
  return `${b}${g}${r}`;
}

export function intervalTokenFromMinutes(minutes) {
  const m = Math.round(Number(minutes || 0));
  if (m <= 0) return "0m";
  if (m % 60 === 0 && [1, 2, 3, 4, 6, 12, 24].includes(m / 60)) return `${m / 60}h`;
  if ([15, 30].includes(m)) return `${m}m`;
  return "3h";
}

/**
 * Zero-popup two-step inline confirmation directly on a destructive button.
 * First click arms the button ("Confirm ...?"); second click within 5s executes onConfirm.
 */
export function bindInlineConfirm(btn, confirmLabel, onConfirm) {
  if (!btn) return;
  let armed = false;
  let timer = null;
  let originalText = "";

  const labelTarget = () => btn.querySelector("span") || btn;

  const reset = () => {
    armed = false;
    if (timer) {
      window.clearTimeout(timer);
      timer = null;
    }
    btn.classList.remove("is-confirming");
    if (originalText) labelTarget().textContent = originalText;
  };

  btn.addEventListener("click", async () => {
    if (!armed) {
      originalText = labelTarget().textContent;
      armed = true;
      btn.classList.add("is-confirming");
      labelTarget().textContent = confirmLabel;
      timer = window.setTimeout(reset, 5000);
      return;
    }
    reset();
    await onConfirm();
  });
}

export function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}
