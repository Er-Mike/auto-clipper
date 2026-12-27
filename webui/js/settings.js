// View 5: Settings — Creator Profiles (RGB <-> BGR + Live 9:16 Preview), AI/LLM, Pipeline & Storage.

import {
  $,
  api,
  toast,
  formatBytes,
  bgrToHex,
  hexToBgr,
  bindInlineConfirm,
  escapeHtml,
} from "./api.js?v=20261227";
import {
  setSelectOptions,
  getSelectValue,
  setSelectValue,
  getSwitch,
  setSwitch,
  getStepper,
  setStepper,
  getColor,
  setColor,
} from "./components.js?v=20261227";
import { applyProfileDefaultsToForm, collectPipelineUiState } from "./pipeline.js?v=20261227";
import { updateUiState } from "./ui_state.js?v=20261227";

let profilesState = { active_slug: "", items: [], default_template: {} };
const VALID_SETTINGS_TABS = new Set(["profiles", "llm", "defaults", "storage"]);
let selectedSlug = null;
let previewTimer = null;
let previewBlobUrl = null;
let clearedKeys = new Set();

export function hydrateSettings(boot) {
  const { options, config, profiles, llm_status } = boot;
  profilesState = profiles;

  setSelectOptions("pf-layout", options.layouts, "smart_split");
  setSelectOptions("pf-preset", options.split_presets, "cam_bottom_left");
  setSelectOptions("pf-lang", options.languages, "en");
  setSelectOptions("pf-mode", options.modes, "auto");
  setSelectOptions("pf-hook-source", options.hook_sources, "auto");
  setSelectOptions("pf-hook-pos", options.hook_positions, "top_safe");
  setSelectOptions("pf-wm-pos", options.watermark_positions, "top_left_safe");
  setSelectOptions("llm-provider", options.llm_providers, config.llm?.provider || "auto");
  setSelectOptions(
    "cfg-cookies-browser",
    options.cookie_browsers || [
      { value: "", label: "None" },
      { value: "chrome", label: "chrome" },
      { value: "chromium", label: "chromium" },
      { value: "brave", label: "brave" },
      { value: "firefox", label: "firefox" },
      { value: "edge", label: "edge" },
    ],
    config.download?.cookies_from_browser || ""
  );

  renderProfilesList();
  const initial =
    profilesState.items.find((p) => p.slug === profilesState.active_slug) ||
    profilesState.items[0] ||
    structuredClone(profilesState.default_template);
  loadProfileIntoEditor(initial, Boolean(profilesState.items.length));

  fillLlmSettings(config.llm || {}, llm_status);
  fillPipelineDefaults(config);
}

export function switchSettingsSubtab(tab, { silent = false } = {}) {
  if (!VALID_SETTINGS_TABS.has(tab)) return;
  document.querySelectorAll("#set-subtabs .pill-opt").forEach((b) => {
    b.classList.toggle("is-active", b.dataset.setTab === tab);
  });
  $("set-pane-profiles").hidden = tab !== "profiles";
  $("set-pane-llm").hidden = tab !== "llm";
  $("set-pane-defaults").hidden = tab !== "defaults";
  $("set-pane-storage").hidden = tab !== "storage";

  if (!silent) {
    updateUiState({ settings_tab: tab });
  }
  if (tab === "profiles") requestProfilePreview();
  if (tab === "storage") refreshStorageCache();
}

export function hydrateSettingsUiState(uiState = {}) {
  if (typeof uiState?.settings_tab === "string" && VALID_SETTINGS_TABS.has(uiState.settings_tab)) {
    switchSettingsSubtab(uiState.settings_tab, { silent: true });
  }
}

// ---------------------------------------------------------------------------
// Creator Profiles
// ---------------------------------------------------------------------------
function renderProfilesList() {
  const host = $("prof-list");
  host.innerHTML = "";
  if (!profilesState.items.length) {
    host.innerHTML = `<div class="empty-box" style="padding: 14px; font-size: 12.5px;">No saved profiles yet. Customize the form and click Save Profile.</div>`;
    return;
  }
  for (const p of profilesState.items) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `profile-list-btn${p.slug === selectedSlug ? " is-selected" : ""}`;
    btn.innerHTML = `
      <span>${escapeHtml(p.name || p.slug)}</span>
      ${p.slug === profilesState.active_slug ? `<span class="pill-badge tone-sage" style="height: 20px; font-size: 11px;">Active</span>` : ""}
    `;
    btn.addEventListener("click", () => loadProfileIntoEditor(p, true));
    host.appendChild(btn);
  }
}

function loadProfileIntoEditor(profile, isSaved) {
  selectedSlug = isSaved ? profile.slug : null;
  renderProfilesList();

  const sub = profile.subtitles || {};
  const hk = profile.hook_banner || {};
  const br = profile.branding || {};
  const aud = profile.audio || {};

  $("prof-heading").textContent = isSaved ? profile.name || profile.slug : "New Profile Draft";
  $("prof-del-btn").disabled = !isSaved;
  $("prof-activate-btn").disabled = !isSaved;

  $("pf-name").value = profile.name || "New Creator";
  setSelectValue("pf-layout", profile.layout || "smart_split");
  setSelectValue("pf-preset", profile.split_preset || "cam_bottom_left");
  setSelectValue("pf-lang", profile.lang || "en");
  setSelectValue("pf-mode", profile.mode || "auto");
  setStepper("pf-lufs", aud.target_lufs ?? -14.0);
  setSwitch("pf-audio-norm", Boolean(aud.normalize ?? true));
  setSwitch("pf-audio-cut", Boolean(aud.cut_silences ?? false));

  $("pf-sub-font").value = sub.font || "Montserrat ExtraBold";
  setStepper("pf-sub-size", sub.font_size ?? 84);
  setStepper("pf-sub-margin", sub.margin_v_default ?? 560);
  setColor("pf-sub-text", bgrToHex(sub.text_color || "FFFFFF"));
  setColor("pf-sub-hi", bgrToHex(sub.highlight_color || "00FFFF"));
  setColor("pf-sub-out", bgrToHex(sub.outline_color || "000000"));
  setSwitch("pf-sub-upper", Boolean(sub.uppercase ?? true));

  setSwitch("pf-hook-enabled", Boolean(hk.enabled ?? true));
  setSwitch("pf-hook-upper", Boolean(hk.uppercase ?? true));
  setStepper("pf-hook-dur", hk.duration_seconds ?? 3.0);
  setSelectValue("pf-hook-source", hk.source || "auto");
  setSelectValue("pf-hook-pos", hk.position || "top_safe");
  setStepper("pf-hook-size", hk.font_size ?? 58);
  setColor("pf-hook-text", bgrToHex(hk.text_color || "FFFFFF"));
  setColor("pf-hook-accent", bgrToHex(hk.accent_color || "00FFFF"));

  $("pf-wm-text").value = br.watermark || "";
  setSelectValue("pf-wm-pos", br.watermark_position || "top_left_safe");
  setStepper("pf-wm-size", br.watermark_font_size ?? 34);
  $("pf-extra-tags").value = (br.extra_hashtags || []).join(" ");
  $("pf-footer").value = br.caption_footer || "";

  scheduleProfilePreview();
}

function collectProfileDraft() {
  const extraTags = $("pf-extra-tags").value
    .split(/[\s,;]+/)
    .map((t) => t.trim())
    .filter(Boolean);

  return {
    slug: selectedSlug || "",
    name: $("pf-name").value.trim() || "New Creator",
    layout: getSelectValue("pf-layout"),
    split_preset: getSelectValue("pf-preset"),
    lang: getSelectValue("pf-lang"),
    mode: getSelectValue("pf-mode"),
    audio: {
      normalize: getSwitch("pf-audio-norm"),
      cut_silences: getSwitch("pf-audio-cut"),
      target_lufs: Number(getStepper("pf-lufs") ?? -14.0),
    },
    subtitles: {
      font: $("pf-sub-font").value.trim() || "Montserrat ExtraBold",
      font_size: Math.round(getStepper("pf-sub-size") || 84),
      margin_v_default: Math.round(getStepper("pf-sub-margin") || 560),
      text_color: hexToBgr(getColor("pf-sub-text")),
      highlight_color: hexToBgr(getColor("pf-sub-hi")),
      outline_color: hexToBgr(getColor("pf-sub-out")),
      uppercase: getSwitch("pf-sub-upper"),
    },
    hook_banner: {
      enabled: getSwitch("pf-hook-enabled"),
      uppercase: getSwitch("pf-hook-upper"),
      duration_seconds: Number(getStepper("pf-hook-dur") || 3.0),
      source: getSelectValue("pf-hook-source"),
      position: getSelectValue("pf-hook-pos"),
      font_size: Math.round(getStepper("pf-hook-size") || 58),
      text_color: hexToBgr(getColor("pf-hook-text")),
      accent_color: hexToBgr(getColor("pf-hook-accent")),
    },
    branding: {
      watermark: $("pf-wm-text").value.trim(),
      watermark_position: getSelectValue("pf-wm-pos"),
      watermark_font_size: Math.round(getStepper("pf-wm-size") || 34),
      extra_hashtags: extraTags,
      caption_footer: $("pf-footer").value.trim(),
    },
  };
}

function scheduleProfilePreview() {
  if (previewTimer) window.clearTimeout(previewTimer);
  previewTimer = window.setTimeout(requestProfilePreview, 220);
}

export async function requestProfilePreview() {
  if ($("set-pane-profiles").hidden) return;
  try {
    const resp = await fetch("/api/profiles/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(collectProfileDraft()),
    });
    if (!resp.ok) return;
    const blob = await resp.blob();
    if (previewBlobUrl) URL.revokeObjectURL(previewBlobUrl);
    previewBlobUrl = URL.createObjectURL(blob);
    $("prof-preview-img").src = previewBlobUrl;
  } catch {
    // ignore transient preview error
  }
}

// ---------------------------------------------------------------------------
// AI / LLM & Pipeline Defaults
// ---------------------------------------------------------------------------
function fillLlmSettings(llm, llmStatus) {
  setSelectValue("llm-provider", llm.provider || "auto");
  setStepper("llm-chunk-mins", llm.chunk_minutes ?? 20);
  setStepper("llm-timeout", llm.timeout_seconds ?? 60);
  setStepper("llm-temp", llm.temperature ?? 0.3);
  setSwitch("llm-use-social", Boolean(llm.use_for_social_copy ?? true));

  $("llm-gemini-model").value = llm.gemini_model || "gemini-2.5-flash";
  $("llm-groq-model").value = llm.groq_model || "llama-3.3-70b-versatile";
  $("llm-openai-model").value = llm.openai_model || "gpt-4o-mini";
  $("llm-openai-url").value = llm.openai_base_url || "https://api.openai.com/v1";
  $("llm-ollama-url").value = llm.ollama_url || "http://localhost:11434/api/generate";
  $("llm-ollama-model").value = llm.ollama_model || "qwen2.5:7b";

  for (const p of ["gemini", "groq", "openai_compat"]) {
    $(`llm-key-status-${p}`).textContent = llm.key_statuses?.[p] || "not set";
    $(`llm-key-${p}`).value = "";
  }
  clearedKeys.clear();
  $("llm-active-summary").textContent = `Active engine: ${llmStatus?.label || "auto"}`;
}

function fillPipelineDefaults(config) {
  const clips = config.clips || {};
  const audio = config.audio || {};
  const enc = config.encode || {};
  const cov = config.cover || {};
  const dl = config.download || {};

  setSelectValue("cfg-cookies-browser", dl.cookies_from_browser || "");
  if ($("cfg-cookies-file")) $("cfg-cookies-file").value = dl.cookies_file || "";

  setStepper("cfg-min-sec", clips.min_seconds ?? 25);
  setStepper("cfg-max-sec", clips.max_seconds ?? 60);
  setStepper("cfg-end-pad", clips.end_pad_seconds ?? 0.8);

  setStepper("cfg-target-lufs", audio.target_lufs ?? -14.0);
  setStepper("cfg-true-peak", audio.true_peak_db ?? -1.5);
  setStepper("cfg-sil-db", audio.silence_threshold_db ?? -35);
  setStepper("cfg-sil-sec", audio.min_silence_seconds ?? 0.65);
  setStepper("cfg-highpass", audio.highpass_hz ?? 75);
  setSwitch("cfg-two-pass", Boolean(audio.two_pass_loudnorm ?? true));

  setStepper("cfg-nvenc-cq", enc.nvenc_cq ?? 23);
  setStepper("cfg-x264-crf", enc.x264_crf ?? 20);
  $("cfg-audio-br").value = enc.audio_bitrate || "192k";
  setSwitch("cfg-prefer-nvenc", Boolean(enc.prefer_nvenc ?? true));

  setStepper("cfg-cover-q", cov.jpeg_quality ?? 94);
  setSwitch("cfg-cover-enabled", Boolean(cov.enabled ?? true));
  setSwitch("cfg-cover-attach", Boolean(cov.attach_to_mp4 ?? true));
}

// ---------------------------------------------------------------------------
// Workspace Cache & Storage
// ---------------------------------------------------------------------------
export async function refreshStorageCache(ctx) {
  try {
    const data = await api("/api/workspace/cache");
    $("ws-cache-total").textContent = formatBytes(data.total_bytes);
    ctx?.updateTopCacheLabel(data.total_bytes);

    const list = $("ws-cache-list");
    list.innerHTML = "";
    if (!data.entries.length) {
      list.innerHTML = `<div class="storage-row"><span class="muted-text">Workspace cache is clean</span><span class="mono">0 B</span></div>`;
    } else {
      for (const e of data.entries) {
        const row = document.createElement("div");
        row.className = "storage-row";
        row.innerHTML = `<span class="mono">${escapeHtml(e.name)}${e.is_dir ? "/" : ""}</span><span class="mono muted-text">${formatBytes(e.bytes)}</span>`;
        list.appendChild(row);
      }
    }

    const prot = $("ws-protected-list");
    prot.innerHTML = "";
    for (const fname of data.protected_files || []) {
      const badge = document.createElement("span");
      badge.className = "pill-badge tone-sage mono";
      badge.textContent = fname;
      prot.appendChild(badge);
    }
  } catch (err) {
    toast(err.message, "err");
  }
}

// ---------------------------------------------------------------------------
// Init & Event Wiring
// ---------------------------------------------------------------------------
export function initSettingsView(ctx) {
  document.querySelectorAll("#set-subtabs .pill-opt").forEach((btn) => {
    btn.addEventListener("click", () => switchSettingsSubtab(btn.dataset.setTab));
  });

  // Live preview updates across custom & text controls inside #set-pane-profiles
  const profPane = $("set-pane-profiles");
  profPane.querySelectorAll("input, .ui-select, .ui-switch, .ui-stepper, .ui-color").forEach((el) => {
    el.addEventListener("input", scheduleProfilePreview);
    el.addEventListener("change", scheduleProfilePreview);
  });
  $("prof-preview-refresh").addEventListener("click", requestProfilePreview);

  $("prof-new-btn").addEventListener("click", () => {
    const draft = structuredClone(profilesState.default_template);
    draft.slug = "";
    draft.name = "New Creator";
    loadProfileIntoEditor(draft, false);
  });

  $("prof-dup-btn").addEventListener("click", () => {
    const copy = collectProfileDraft();
    copy.slug = "";
    copy.name = `${copy.name} Copy`;
    loadProfileIntoEditor(copy, false);
  });

  $("prof-save-btn").addEventListener("click", async () => {
    try {
      const res = await api("/api/profiles", {
        method: "POST",
        body: { profile: collectProfileDraft(), set_active: false },
      });
      profilesState.items = res.items;
      profilesState.active_slug = res.active_slug;
      ctx.syncProfilesState(profilesState);
      loadProfileIntoEditor(res.profile, true);
      toast(`Profile "${res.profile.name}" saved`, "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("prof-activate-btn").addEventListener("click", async () => {
    if (!selectedSlug) return;
    try {
      await api("/api/profiles/active", { method: "POST", body: { slug: selectedSlug } });
      profilesState.active_slug = selectedSlug;
      ctx.syncProfilesState(profilesState);
      const active = profilesState.items.find((p) => p.slug === selectedSlug);
      if (active) applyProfileDefaultsToForm(active);
      updateUiState({ profile: selectedSlug, ...collectPipelineUiState() });
      renderProfilesList();
      toast("Active creator profile updated", "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  bindInlineConfirm($("prof-del-btn"), "Confirm Delete?", async () => {
    if (!selectedSlug) return;
    try {
      const res = await api(`/api/profiles/${encodeURIComponent(selectedSlug)}`, { method: "DELETE" });
      profilesState.items = res.items;
      profilesState.active_slug = res.active_slug;
      ctx.syncProfilesState(profilesState);
      const next = profilesState.items[0] || structuredClone(profilesState.default_template);
      loadProfileIntoEditor(next, Boolean(profilesState.items.length));
      toast("Profile deleted", "info");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // AI / LLM actions
  document.querySelectorAll("[data-clear-key]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const prov = btn.dataset.clearKey;
      clearedKeys.add(prov);
      $(`llm-key-${prov}`).value = "";
      $(`llm-key-status-${prov}`).textContent = "will clear on save";
    });
  });

  $("llm-save-btn").addEventListener("click", async () => {
    try {
      const keys = {};
      for (const p of ["gemini", "groq", "openai_compat"]) {
        const val = $(`llm-key-${p}`).value.trim();
        if (val) keys[p] = val;
      }
      const res = await api("/api/config/llm", {
        method: "POST",
        body: {
          provider: getSelectValue("llm-provider"),
          gemini_model: $("llm-gemini-model").value.trim(),
          groq_model: $("llm-groq-model").value.trim(),
          openai_base_url: $("llm-openai-url").value.trim(),
          openai_model: $("llm-openai-model").value.trim(),
          temperature: Number(getStepper("llm-temp") ?? 0.3),
          timeout_seconds: Math.round(getStepper("llm-timeout") || 60),
          chunk_minutes: Math.round(getStepper("llm-chunk-mins") || 20),
          use_for_social_copy: getSwitch("llm-use-social"),
          ollama_url: $("llm-ollama-url").value.trim(),
          ollama_model: $("llm-ollama-model").value.trim(),
          keys,
          clear_keys: Array.from(clearedKeys),
        },
      });
      fillLlmSettings(res.config, res.llm_status);
      ctx.state.llm_status = res.llm_status;
      ctx.updateSidebarStatusMeta();
      toast("LLM settings saved", "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("llm-test-btn").addEventListener("click", async () => {
    const out = $("llm-test-result");
    out.textContent = "Testing connection...";
    try {
      const keys = {};
      for (const p of ["gemini", "groq", "openai_compat"]) {
        const val = $(`llm-key-${p}`).value.trim();
        if (val) keys[p] = val;
      }
      const res = await api("/api/llm/test", {
        method: "POST",
        body: {
          provider: getSelectValue("llm-provider"),
          gemini_model: $("llm-gemini-model").value.trim(),
          groq_model: $("llm-groq-model").value.trim(),
          openai_base_url: $("llm-openai-url").value.trim(),
          openai_model: $("llm-openai-model").value.trim(),
          ollama_url: $("llm-ollama-url").value.trim(),
          ollama_model: $("llm-ollama-model").value.trim(),
          keys,
        },
      });
      out.textContent = res.message;
      toast(res.ok ? "Connection verified" : res.message, res.ok ? "ok" : "err");
    } catch (err) {
      out.textContent = err.message;
      toast(err.message, "err");
    }
  });

  // Pipeline & Audio surgical defaults save
  $("cfg-pipeline-save-btn").addEventListener("click", async () => {
    try {
      await api("/api/config/pipeline", {
        method: "POST",
        body: {
          clips: {
            min_seconds: Math.round(getStepper("cfg-min-sec") || 25),
            max_seconds: Math.round(getStepper("cfg-max-sec") || 60),
            end_pad_seconds: Number(getStepper("cfg-end-pad") ?? 0.8),
          },
          audio: {
            target_lufs: Number(getStepper("cfg-target-lufs") ?? -14.0),
            true_peak_db: Number(getStepper("cfg-true-peak") ?? -1.5),
            silence_threshold_db: Number(getStepper("cfg-sil-db") ?? -35),
            min_silence_seconds: Number(getStepper("cfg-sil-sec") ?? 0.65),
            highpass_hz: Math.round(getStepper("cfg-highpass") || 75),
            two_pass_loudnorm: getSwitch("cfg-two-pass"),
          },
          encode: {
            prefer_nvenc: getSwitch("cfg-prefer-nvenc"),
            nvenc_cq: Math.round(getStepper("cfg-nvenc-cq") || 23),
            x264_crf: Math.round(getStepper("cfg-x264-crf") || 20),
            audio_bitrate: $("cfg-audio-br").value.trim() || "192k",
          },
          cover: {
            enabled: getSwitch("cfg-cover-enabled"),
            attach_to_mp4: getSwitch("cfg-cover-attach"),
            jpeg_quality: Math.round(getStepper("cfg-cover-q") || 94),
          },
          download: {
            cookies_from_browser: getSelectValue("cfg-cookies-browser") || "",
            cookies_file: ($("cfg-cookies-file")?.value || "").trim(),
          },
        },
      });
      toast("Pipeline defaults saved", "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // Workspace cache buttons
  $("ws-refresh-cache-btn").addEventListener("click", () => refreshStorageCache(ctx));
  bindInlineConfirm($("ws-clear-cache-btn"), "Confirm Clear?", async () => {
    await ctx.clearWorkspaceCacheNow();
    await refreshStorageCache(ctx);
  });
  bindInlineConfirm($("ws-clean-batch-btn"), "Confirm Clean?", async () => {
    try {
      const res = await api("/api/workspace/batch-cache/clean", { method: "POST" });
      toast(`Cleaned ${res.cleaned} batch slot(s) (${formatBytes(res.freed_bytes)})`, "ok");
      await refreshStorageCache(ctx);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // Reset UI Defaults & Reset Saved Settings (keeping keys, accounts, queues & profiles intact)
  $("set-reset-ui-btn")?.addEventListener("click", () => {
    ctx.resetUiDefaults();
  });
  bindInlineConfirm($("set-reset-config-btn"), "Confirm Reset? (Keys Kept)", async () => {
    await ctx.resetSavedSettings();
  });
}
