// Auto-Clipper Studio Shell: 5-View Router, Theme Switcher, Top Utility Bar, Docked Console & Live SSE.

import { $, api, toast, formatBytes, bindInlineConfirm } from "./api.js?v=20261227";
import {
  initAllCustomControls,
  setSelectOptions,
  getSwitch,
} from "./components.js?v=20261227";
import {
  initPipelineView,
  hydratePipeline,
  applyProfileDefaultsToForm,
  updatePipelineRunnerUI,
  updatePipelineWorkspaceBadges,
  loadStageContent,
  switchPipelineStageTab,
} from "./pipeline.js?v=20261227";
import { initReviewView, refreshReviewView } from "./review.js?v=20261227";
import { initClipsView, refreshClipsView, toggleClipsVideoPlayback } from "./clips.js?v=20261227";
import { initPublishView, hydratePublishOptions, refreshPublishView } from "./publish.js?v=20261227";
import {
  initSettingsView,
  hydrateSettings,
  switchSettingsSubtab,
  refreshStorageCache,
  requestProfilePreview,
} from "./settings.js?v=20261227";

const VIEW_META = {
  pipeline: {
    title: "Pipeline",
    sub: "Transform 16:9 streams and VODs into 9:16 vertical clips",
  },
  review: {
    title: "Clip Review Studio",
    sub: "Refine timestamps, inspect frames, and edit word-level subtitle transcripts",
  },
  clips: {
    title: "Rendered Clips",
    sub: "Preview 9:16 outputs, polish social copy, and enqueue posts",
  },
  publish: {
    title: "Publish & Scheduler",
    sub: "Manage Buffer, TikTok, YouTube Shorts, Instagram Reels, and background queue",
  },
  settings: {
    title: "Studio Settings",
    sub: "Creator profiles, AI providers, audio mastering, and workspace storage",
  },
};

const STEP_NUM = { download: 1, transcribe: 2, find: 3, render: 4, publish: 5 };

let activeView = "pipeline";
let sse = null;

const ctx = {
  state: {},

  navigate(viewName, opts = {}) {
    if (!VIEW_META[viewName]) return;
    activeView = viewName;
    if (window.location.hash !== `#${viewName}`) {
      window.history.replaceState(null, "", `#${viewName}`);
    }

    document.querySelectorAll(".nav-item[data-view]").forEach((btn) => {
      const current = btn.dataset.view === viewName;
      btn.classList.toggle("is-active", current);
      if (current) btn.setAttribute("aria-current", "page");
      else btn.removeAttribute("aria-current");
    });

    document.querySelectorAll(".view").forEach((sec) => {
      sec.classList.toggle("is-active", sec.id === `view-${viewName}`);
    });

    $("topbar-title").textContent = VIEW_META[viewName].title;
    $("topbar-sub").textContent = VIEW_META[viewName].sub;

    if (viewName === "pipeline") {
      loadStageContent(ctx);
    } else if (viewName === "review") {
      refreshReviewView(ctx);
    } else if (viewName === "clips") {
      refreshClipsView(opts, ctx);
    } else if (viewName === "publish") {
      refreshPublishView(ctx);
    } else if (viewName === "settings") {
      if (opts.settingsTab) switchSettingsSubtab(opts.settingsTab);
      requestProfilePreview();
      refreshStorageCache(ctx);
    }
  },

  setNavBadge(view, count) {
    const el = $(`nav-badge-${view}`);
    if (!el) return;
    const n = Number(count || 0);
    el.hidden = n <= 0;
    el.textContent = String(n);
  },

  syncProfilesState(profilesState) {
    ctx.state.profiles = profilesState;
    const opts = [{ value: "", label: "Default (config.json)" }];
    for (const p of profilesState.items || []) {
      opts.push({ value: p.slug, label: p.name || p.slug });
    }
    setSelectOptions("top-profile-select", opts, profilesState.active_slug || "");
    ctx.updateSidebarStatusMeta();
  },

  updateSidebarStatusMeta() {
    const slug = ctx.state.profiles?.active_slug || "";
    const prof = (ctx.state.profiles?.items || []).find((p) => p.slug === slug);
    $("sidebar-profile-val").textContent = prof ? prof.name : "Default";

    const llmLabel = ctx.state.llm_status?.label || "Auto";
    $("sidebar-llm-val").textContent = llmLabel.split("(")[0].trim();
  },

  updateTopCacheLabel(bytes) {
    const n = Number(bytes || 0);
    $("top-clear-cache-label").textContent = n > 0 ? `Clear Cache (${formatBytes(n)})` : "Cache Clean";
  },

  async clearWorkspaceCacheNow() {
    try {
      const res = await api("/api/workspace/cache/clear", { method: "POST" });
      toast(`Cache cleared (${formatBytes(res.freed_bytes)} freed)`, "ok");
      await refreshBootstrapCounters();
    } catch (err) {
      toast(err.message, "err");
    }
  },

  expandConsole() {
    $("console-drawer").classList.add("is-expanded");
  },

  toggleConsole() {
    $("console-drawer").classList.toggle("is-expanded");
  },
};

// ---------------------------------------------------------------------------
// Theme Switcher (Warm Cream default + Warm Espresso dark)
// ---------------------------------------------------------------------------
function applyTheme(theme) {
  const clean = theme === "dark" ? "dark" : "light";
  document.documentElement.setAttribute("data-theme", clean);
  try {
    localStorage.setItem("autoclipper_theme", clean);
  } catch {
    // ignore storage restriction
  }
  document.querySelectorAll("[data-theme-pick]").forEach((btn) => {
    btn.classList.toggle("is-active", btn.dataset.themePick === clean);
  });
}

// ---------------------------------------------------------------------------
// Docked Console & Live Runner Status
// ---------------------------------------------------------------------------
function appendConsoleEntry(entry) {
  const well = $("console-lines");
  if (!well) return;
  if (entry.replace && well.lastElementChild) {
    well.lastElementChild.textContent = entry.text;
    well.lastElementChild.className = `log-line kind-${entry.kind || "plain"}`;
  } else {
    const div = document.createElement("div");
    div.className = `log-line kind-${entry.kind || "plain"}`;
    div.textContent = entry.text;
    well.appendChild(div);
    while (well.childElementCount > 1500) {
      well.firstElementChild.remove();
    }
  }
  if (entry.text && entry.text.trim()) {
    $("console-last-line").textContent = entry.text.trim();
  }
  if (getSwitch("console-autoscroll")) {
    well.scrollTop = well.scrollHeight;
  }
}

function updateGlobalRunnerChrome(state) {
  const running = Boolean(state.running);
  const pill = $("sidebar-status-pill");
  const dot = $("sidebar-status-dot");
  const txt = $("sidebar-status-text");
  const stopBtn = $("sidebar-stop-btn");

  const cDot = $("console-status-dot");
  const cBadge = $("console-state-badge");

  pill.className = "status-pill";
  dot.className = "status-dot";
  cDot.className = "status-dot";
  cBadge.className = "pill-badge";

  if (running) {
    const stepNum = STEP_NUM[state.active_step];
    const label = stepNum ? `Running (${stepNum}/5)` : "Running";
    pill.classList.add("is-running");
    dot.classList.add("is-running");
    cDot.classList.add("is-running");
    cBadge.classList.add("tone-coral");
    txt.textContent = label;
    cBadge.textContent = state.active_step ? `${label} ${state.active_step}` : label;
    stopBtn.hidden = false;
  } else {
    stopBtn.hidden = true;
    if (state.status === "done") {
      pill.classList.add("is-ok");
      dot.classList.add("is-ok");
      cDot.classList.add("is-ok");
      cBadge.classList.add("tone-sage");
      txt.textContent = "Done";
      cBadge.textContent = "Done";
    } else if (state.status === "error") {
      pill.classList.add("is-err");
      dot.classList.add("is-err");
      cDot.classList.add("is-err");
      cBadge.classList.add("tone-rose");
      txt.textContent = "Error";
      cBadge.textContent = `Error (${state.exit_code ?? 1})`;
    } else if (state.status === "stopped") {
      pill.classList.add("is-warn");
      dot.classList.add("is-warn");
      cDot.classList.add("is-warn");
      cBadge.classList.add("tone-amber");
      txt.textContent = "Stopped";
      cBadge.textContent = "Stopped";
    } else {
      txt.textContent = "Idle";
      cBadge.textContent = "Idle";
    }
  }

  updatePipelineRunnerUI(state);
}

async function refreshBootstrapCounters() {
  try {
    const boot = await api("/api/bootstrap");
    ctx.state = boot;
    updatePipelineWorkspaceBadges(boot.workspace);
    ctx.updateTopCacheLabel(boot.workspace.cache_bytes);
    ctx.setNavBadge("review", boot.workspace.review_clips_count);
    ctx.setNavBadge("clips", boot.workspace.rendered_count);
    ctx.setNavBadge("publish", boot.workspace.pending_queue_count);
  } catch {
    // ignore transient poll error
  }
}

function connectRunnerStream() {
  if (sse) sse.close();
  sse = new EventSource("/api/runner/stream");

  sse.addEventListener("init", (ev) => {
    const snap = JSON.parse(ev.data);
    $("console-lines").innerHTML = "";
    for (const line of snap.lines || []) appendConsoleEntry(line);
    updateGlobalRunnerChrome(snap);
    if (snap.running) ctx.expandConsole();
  });

  sse.addEventListener("log", (ev) => {
    appendConsoleEntry(JSON.parse(ev.data));
  });

  sse.addEventListener("clear", () => {
    $("console-lines").innerHTML = "";
    $("console-last-line").textContent = "Console cleared";
  });

  sse.addEventListener("state", (ev) => {
    const st = JSON.parse(ev.data);
    updateGlobalRunnerChrome(st);
    if (st.running) ctx.expandConsole();
  });

  sse.addEventListener("done", async (ev) => {
    const st = JSON.parse(ev.data);
    updateGlobalRunnerChrome(st);
    await refreshBootstrapCounters();

    if (st.status === "done") {
      if (st.is_preview) {
        await switchPipelineStageTab("split");
        toast("Split preview generated", "ok");
      } else if (st.review_ready) {
        toast("Clip discovery complete — opening Review Studio", "ok");
        ctx.navigate("review");
      } else {
        toast("Pipeline finished", "ok");
        if (activeView === "pipeline") loadStageContent(ctx);
        if (activeView === "review") refreshReviewView(ctx);
        if (activeView === "clips") refreshClipsView({}, ctx);
        if (activeView === "publish") refreshPublishView(ctx);
      }
    } else if (st.status === "error") {
      ctx.expandConsole();
      toast(`Process exited with code ${st.exit_code}`, "err");
    }
  });
}

// ---------------------------------------------------------------------------
// Application Bootstrap
// ---------------------------------------------------------------------------
async function bootStudio() {
  // Hydrate theme button state
  applyTheme(document.documentElement.getAttribute("data-theme") || "light");
  document.querySelectorAll("[data-theme-pick]").forEach((btn) => {
    btn.addEventListener("click", () => applyTheme(btn.dataset.themePick));
  });

  // Boot all declarative custom WebKitGTK-safe controls
  initAllCustomControls(document);

  // Init views
  initPipelineView(ctx);
  initReviewView(ctx);
  initClipsView(ctx);
  initPublishView(ctx);
  initSettingsView(ctx);

  // Sidebar navigation
  document.querySelectorAll(".nav-item[data-view]").forEach((btn) => {
    btn.addEventListener("click", () => ctx.navigate(btn.dataset.view));
  });

  $("sidebar-stop-btn").addEventListener("click", async () => {
    await api("/api/runner/stop", { method: "POST" });
    toast("Stopping active run...", "info");
  });
  $("sidebar-profile-btn").addEventListener("click", () => ctx.navigate("settings", { settingsTab: "profiles" }));
  $("sidebar-llm-btn").addEventListener("click", () => ctx.navigate("settings", { settingsTab: "llm" }));

  // Top Utility Bar
  $("top-profile-select").addEventListener("change", async (e) => {
    const slug = e.detail.value;
    try {
      await api("/api/profiles/active", { method: "POST", body: { slug } });
      if (ctx.state.profiles) ctx.state.profiles.active_slug = slug;
      const found = (ctx.state.profiles?.items || []).find((p) => p.slug === slug);
      if (found) applyProfileDefaultsToForm(found);
      ctx.updateSidebarStatusMeta();
      toast(found ? `Applied profile "${found.name}"` : "Using config.json defaults", "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  bindInlineConfirm($("top-clear-cache-btn"), "Confirm Clear?", () => ctx.clearWorkspaceCacheNow());

  $("top-open-output-btn").addEventListener("click", async () => {
    try {
      await api("/api/system/open-output", { method: "POST" });
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // Docked Console Drawer controls
  $("console-toggle-area").addEventListener("click", () => ctx.toggleConsole());
  $("console-expand-btn").addEventListener("click", () => ctx.toggleConsole());
  $("console-clear-btn").addEventListener("click", async () => {
    await api("/api/runner/clear-log", { method: "POST" });
  });
  $("console-copy-btn").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText($("console-lines").innerText || "");
      toast("Console log copied", "ok");
    } catch {
      toast("Could not access clipboard", "err");
    }
  });

  // Keyboard shortcuts (Alt+1..5 view switch, Space play/pause in Clips)
  window.addEventListener("keydown", (e) => {
    const tag = (e.target?.tagName || "").toLowerCase();
    const typing = tag === "input" || tag === "textarea";
    if (e.altKey && !typing) {
      const map = { "1": "pipeline", "2": "review", "3": "clips", "4": "publish", "5": "settings" };
      if (map[e.key]) {
        e.preventDefault();
        ctx.navigate(map[e.key]);
      }
    }
    if (e.code === "Space" && !typing && activeView === "clips") {
      e.preventDefault();
      toggleClipsVideoPlayback();
    }
  });

  // Fetch initial state & connect live SSE stream
  try {
    const boot = await api("/api/bootstrap");
    ctx.state = boot;
    ctx.syncProfilesState(boot.profiles);
    hydratePipeline(boot);
    hydratePublishOptions(boot.options);
    hydrateSettings(boot);
    ctx.updateSidebarStatusMeta();
    ctx.updateTopCacheLabel(boot.workspace.cache_bytes);

    ctx.setNavBadge("review", boot.workspace.review_clips_count);
    ctx.setNavBadge("clips", boot.workspace.rendered_count);
    ctx.setNavBadge("publish", boot.workspace.pending_queue_count);

    connectRunnerStream();

    const hashView = window.location.hash.replace(/^#/, "").trim();
    if (VIEW_META[hashView] && hashView !== "pipeline") {
      ctx.navigate(hashView);
    }
  } catch (err) {
    toast(`Failed to load workspace: ${err.message}`, "err", 6000);
  }
}

document.addEventListener("DOMContentLoaded", bootStudio);
