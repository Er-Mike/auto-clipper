// View 1: Pipeline — Media Sources, Core Settings, Collapsible Advanced, Auto-Publish & 9:16 Preview Stage.

import { $, api, toast, formatBytes, intervalTokenFromMinutes, escapeHtml } from "./api.js?v=20261227";
import {
  setSelectOptions,
  getSelectValue,
  setSelectValue,
  hasSelectOption,
  getSwitch,
  setSwitch,
  getStepper,
  setStepper,
  getSlider,
  setSlider,
  bindActionMenu,
} from "./components.js?v=20261227";
import { updateUiState } from "./ui_state.js?v=20261227";
import { t } from "./i18n.js?v=20261227";

let selectedLayout = "smart_split";
let activeStageTab = "split"; // split | safezone | recent
let showingSourceGrid = false;
let currentBrowsePath = null;
let pickedFiles = new Set();
let savedFaceRefs = [];
let faceRefsLoaded = false;
let selectedFaceRefs = new Set();
let pendingFaceRefFile = null;

const SINGLE_STEP_ITEMS = [
  { value: "download", label: "Download Source", hint: "Fetch VOD/file + extract 16 kHz audio" },
  { value: "transcribe", label: "Transcribe Audio", hint: "Run local faster-whisper word timestamps" },
  { value: "find", label: "Find Viral Clips", hint: "Rank moments into workspace/clips.json" },
  { value: "render", label: "Render Clips", hint: "Reframe 9:16 + burn dynamic ASS subtitles" },
  { value: "cover", label: "Regenerate Covers", hint: "Rebuild 1080x1920 JPG covers + attached_pic" },
  { value: "copy", label: "Regenerate Social Copy", hint: "Refresh titles, descriptions & hashtags" },
];

function currentPipeLang() {
  return getSelectValue("pipe-lang") || document.documentElement.lang || "en";
}

function syncAiInstructionsClearBtn() {
  const input = $("pipe-ai-instructions");
  const btn = $("pipe-ai-instructions-clear");
  if (!input || !btn) return;
  btn.hidden = !input.value.trim();
}

function syncFaceRefsBadge() {
  const badge = $("pipe-face-refs-badge");
  if (!badge) return;
  const lang = currentPipeLang();
  const n = selectedFaceRefs.size;
  badge.textContent = n > 0 ? t("face_refs_badge_selected", lang, { count: n }) : t("face_refs_badge_auto", lang);
  badge.classList.toggle("tone-amber", n > 0);
}

function renderFaceRefsList() {
  const list = $("pipe-face-refs-list");
  if (!list) return;
  const lang = currentPipeLang();
  // Prune any selected slug that was deleted once initial fetch has completed
  if (faceRefsLoaded) {
    const validSlugs = new Set(savedFaceRefs.map((it) => it.slug));
    for (const s of Array.from(selectedFaceRefs)) {
      if (!validSlugs.has(s)) selectedFaceRefs.delete(s);
    }
  }
  syncFaceRefsBadge();

  if (!savedFaceRefs.length) {
    list.innerHTML = `<span class="face-refs-empty">${escapeHtml(t("face_refs_empty", lang))}</span>`;
    return;
  }

  list.innerHTML = "";
  for (const item of savedFaceRefs) {
    const selected = selectedFaceRefs.has(item.slug);
    const chip = document.createElement("div");
    chip.className = `face-ref-chip${selected ? " is-selected" : ""}`;
    chip.dataset.slug = item.slug;

    const selBtn = document.createElement("button");
    selBtn.type = "button";
    selBtn.className = "face-ref-select";
    selBtn.setAttribute("aria-pressed", String(selected));
    selBtn.title = t("face_refs_toggle_title", lang, { name: item.name });
    selBtn.innerHTML =
      `<img class="face-ref-avatar" src="${escapeHtml(item.url)}?t=${encodeURIComponent(item.created_at || "")}" alt="" />` +
      `<span>${escapeHtml(item.name)}</span>`;
    selBtn.addEventListener("click", () => {
      if (selectedFaceRefs.has(item.slug)) {
        selectedFaceRefs.delete(item.slug);
      } else {
        selectedFaceRefs.add(item.slug);
      }
      renderFaceRefsList();
      updateUiState({ face_refs: Array.from(selectedFaceRefs) });
    });

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "face-ref-del";
    delBtn.title = t("face_refs_delete_title", lang, { name: item.name });
    delBtn.setAttribute("aria-label", t("face_refs_delete_title", lang, { name: item.name }));
    delBtn.innerHTML = "&times;";
    delBtn.addEventListener("click", async (e) => {
      e.stopPropagation();
      try {
        await api(`/api/face-refs/${encodeURIComponent(item.slug)}`, { method: "DELETE" });
        savedFaceRefs = savedFaceRefs.filter((r) => r.slug !== item.slug);
        if (selectedFaceRefs.delete(item.slug)) {
          updateUiState({ face_refs: Array.from(selectedFaceRefs) });
        }
        renderFaceRefsList();
        toast(t("face_refs_toast_deleted", currentPipeLang(), { name: item.name }), "ok");
      } catch (err) {
        toast(err.message, "err");
      }
    });

    chip.appendChild(selBtn);
    chip.appendChild(delBtn);
    list.appendChild(chip);
  }
}

async function loadFaceRefs() {
  try {
    const res = await api("/api/face-refs");
    savedFaceRefs = Array.isArray(res?.items) ? res.items : [];
    faceRefsLoaded = true;
  } catch {
    savedFaceRefs = [];
  }
  renderFaceRefsList();
}

function readFileAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(new Error("Could not read selected image file."));
    reader.readAsDataURL(file);
  });
}

function syncAiInstructionsLocale() {
  const lang = currentPipeLang();
  const label = $("pipe-ai-instructions-label");
  const input = $("pipe-ai-instructions");
  const hint = $("pipe-ai-instructions-hint");
  const clearBtn = $("pipe-ai-instructions-clear");
  const faceLabel = $("pipe-min-face-label");
  const refsTitle = $("pipe-face-refs-title");
  const refName = $("pipe-face-ref-name");
  const refPick = $("pipe-face-ref-pick-btn");
  const refAdd = $("pipe-face-ref-add-btn");
  const refHint = $("pipe-face-refs-hint");
  if (label) label.textContent = t("ai_instructions_label", lang);
  if (input) input.placeholder = t("ai_instructions_placeholder", lang);
  if (hint) hint.innerHTML = t("ai_instructions_hint_html", lang);
  if (clearBtn) clearBtn.textContent = t("ai_instructions_clear", lang);
  if (faceLabel) faceLabel.textContent = t("min_face_label", lang);
  if (refsTitle) refsTitle.textContent = t("face_refs_title", lang);
  if (refName) refName.placeholder = t("face_refs_name_placeholder", lang);
  if (refPick && !pendingFaceRefFile) refPick.textContent = t("face_refs_choose_photo", lang);
  if (refAdd && !refAdd.disabled) refAdd.textContent = t("face_refs_add_btn", lang);
  if (refHint) refHint.textContent = t("face_refs_hint", lang);
  renderFaceRefsList();
}

export function getSelectedPlatformsFromPipeline() {
  const plats = [];
  if (getSwitch("pipe-plat-tiktok")) plats.push("tiktok");
  if (getSwitch("pipe-plat-youtube")) plats.push("youtube");
  if (getSwitch("pipe-plat-instagram")) plats.push("instagram");
  if (getSwitch("pipe-plat-buffer")) plats.push("buffer");
  return plats;
}

export function getPipelineFormPayload(overrides = {}) {
  const rawSources = ($("pipe-sources")?.value || "")
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter((s) => s && !s.startsWith("#"));

  return {
    step: "all",
    sources: rawSources,
    lang: getSelectValue("pipe-lang") || "en",
    mode: getSelectValue("pipe-mode") || "auto",
    count_mode: getSelectValue("pipe-count-mode") || "auto",
    max_clips: Math.max(1, Math.round(getStepper("pipe-max-clips") || 8)),
    min_score: Number(getSlider("pipe-min-score") || 6.0),
    ai_instructions: ($("pipe-ai-instructions")?.value || "").trim(),
    min_face_seconds: Math.max(0, Number(getStepper("pipe-min-face-seconds") || 0)),
    face_refs: Array.from(selectedFaceRefs),
    layout: selectedLayout || "smart_split",
    split_preset: getSelectValue("pipe-split-preset") || "cam_bottom_left",
    profile: getSelectValue("top-profile-select") || "",
    only: ($("pipe-only")?.value || "").trim(),
    time_range: ($("pipe-time-range")?.value || "").trim(),
    normalize_audio: getSwitch("pipe-normalize"),
    cut_silences: getSwitch("pipe-cut-silences"),
    pause_for_review: getSwitch("pipe-pause-review"),
    force: getSwitch("pipe-force"),
    preview_split: false,
    safe_zone: false,
    auto_post: getSwitch("pipe-auto-post"),
    platforms: getSelectedPlatformsFromPipeline(),
    publish_every: getSelectValue("pipe-publish-every") || "3h",
    dry_run: false,
    omit_urls: false,
    ...overrides,
  };
}

export function setLayoutPill(layout) {
  if (!layout) return;
  selectedLayout = layout;
  document.querySelectorAll("#pipe-layout-pills .pill-opt").forEach((btn) => {
    btn.classList.toggle("is-active", btn.dataset.layout === layout);
  });
}

export function collectPipelineUiState() {
  return {
    layout: selectedLayout || "smart_split",
    split_preset: getSelectValue("pipe-split-preset") || "cam_bottom_left",
    mode: getSelectValue("pipe-mode") || "auto",
    count_mode: getSelectValue("pipe-count-mode") || "auto",
    max_clips: Math.max(1, Math.round(getStepper("pipe-max-clips") || 8)),
    min_score: Number(getSlider("pipe-min-score") || 6.0),
    lang: getSelectValue("pipe-lang") || "en",
    whisper_model: getSelectValue("pipe-whisper-model") || "small.en",
    normalize_audio: getSwitch("pipe-normalize"),
    cut_silences: getSwitch("pipe-cut-silences"),
    pause_for_review: getSwitch("pipe-pause-review"),
    auto_post: getSwitch("pipe-auto-post"),
    publish_every: getSelectValue("pipe-publish-every") || "3h",
    platforms: getSelectedPlatformsFromPipeline(),
    advanced_open: !$("pipe-adv-body").hidden,
    ai_instructions: ($("pipe-ai-instructions")?.value || "").trim(),
    min_face_seconds: Math.max(0, Number(getStepper("pipe-min-face-seconds") || 0)),
    face_refs: Array.from(selectedFaceRefs),
    pipeline_stage_tab: activeStageTab || "split",
  };
}

export function hydratePipeline(boot, { skipStageLoad = false } = {}) {
  const { options, config, profiles, platforms, workspace } = boot;

  setSelectOptions("pipe-mode", options.modes, "auto");
  setSelectOptions("pipe-lang", options.languages, config.whisper?.language || "en");
  setSelectOptions("pipe-whisper-model", options.whisper_models, config.whisper?.model || "small.en");
  setSelectOptions("pipe-split-preset", options.split_presets, config.reframe?.split?.preset || "cam_bottom_left");
  setSelectOptions("pipe-count-mode", options.count_modes, config.clips?.count_mode || "auto");
  setSelectOptions(
    "pipe-publish-every",
    options.publish_intervals,
    intervalTokenFromMinutes(config.tiktok?.publish_interval_minutes ?? 180)
  );

  setLayoutPill("smart_split");
  setStepper("pipe-max-clips", config.clips?.max_clips ?? 8);

  const minScore = Number(config.clips?.auto_min_score ?? 6.0);
  setSlider("pipe-min-score", minScore);
  $("pipe-min-score-badge").textContent = minScore.toFixed(1);

  setSwitch("pipe-normalize", Boolean(config.audio?.normalize ?? true));
  setSwitch("pipe-cut-silences", Boolean(config.audio?.cut_silences ?? false));
  setSwitch("pipe-auto-post", Boolean(config.tiktok?.auto_post_after_render ?? false));
  setSwitch("pipe-plat-buffer", Boolean(config.buffer?.enabled ?? false));
  if ($("pipe-ai-instructions")) {
    $("pipe-ai-instructions").value = String(config.clips?.ai_instructions || "").trim();
  }
  setStepper("pipe-min-face-seconds", Math.max(0, Number(config.clips?.min_face_seconds ?? 0)), true);

  syncCountModeUI();
  syncAiInstructionsLocale();
  syncAiInstructionsClearBtn();
  renderPipelinePlatformDots(platforms);
  updatePipelineWorkspaceBadges(workspace);
  updateQueueCounter();
  void loadFaceRefs();

  if (profiles.active_slug) {
    const active = (profiles.items || []).find((p) => p.slug === profiles.active_slug);
    if (active) applyProfileDefaultsToForm(active);
  }
  if (!skipStageLoad) loadStageContent();
}

function setAdvancedAccordionOpen(open) {
  const isOpen = Boolean(open);
  $("pipe-adv-body").hidden = !isOpen;
  $("pipe-adv-toggle").setAttribute("aria-expanded", String(isOpen));
}

function setStageTabVisual(tab) {
  const clean = ["split", "safezone", "recent"].includes(tab) ? tab : "split";
  activeStageTab = clean;
  showingSourceGrid = false;
  document.querySelectorAll("#pipe-stage-tabs .pill-opt").forEach((b) => {
    b.classList.toggle("is-active", b.dataset.stageTab === clean);
  });
}

export function hydratePipelineUiState(uiState = {}) {
  if (!uiState || typeof uiState !== "object") return;

  if (typeof uiState.layout === "string") {
    const pill = document.querySelector(`#pipe-layout-pills .pill-opt[data-layout="${uiState.layout}"]`);
    if (pill) setLayoutPill(uiState.layout);
  }
  if (typeof uiState.mode === "string" && hasSelectOption("pipe-mode", uiState.mode)) {
    setSelectValue("pipe-mode", uiState.mode, true);
  }
  if (typeof uiState.lang === "string" && hasSelectOption("pipe-lang", uiState.lang)) {
    setSelectValue("pipe-lang", uiState.lang, true);
  }
  if (typeof uiState.whisper_model === "string" && hasSelectOption("pipe-whisper-model", uiState.whisper_model)) {
    setSelectValue("pipe-whisper-model", uiState.whisper_model, true);
  }
  if (typeof uiState.split_preset === "string" && hasSelectOption("pipe-split-preset", uiState.split_preset)) {
    setSelectValue("pipe-split-preset", uiState.split_preset, true);
  }
  if (typeof uiState.count_mode === "string" && hasSelectOption("pipe-count-mode", uiState.count_mode)) {
    setSelectValue("pipe-count-mode", uiState.count_mode, true);
  }
  if (typeof uiState.max_clips === "number" && Number.isFinite(uiState.max_clips)) {
    setStepper("pipe-max-clips", Math.max(1, Math.min(50, Math.round(uiState.max_clips))), true);
  }
  if (typeof uiState.min_score === "number" && Number.isFinite(uiState.min_score)) {
    const score = Math.max(1.0, Math.min(9.5, uiState.min_score));
    setSlider("pipe-min-score", score, true);
    $("pipe-min-score-badge").textContent = Number(getSlider("pipe-min-score")).toFixed(1);
  }
  if (typeof uiState.normalize_audio === "boolean") {
    setSwitch("pipe-normalize", uiState.normalize_audio, true);
  }
  if (typeof uiState.cut_silences === "boolean") {
    setSwitch("pipe-cut-silences", uiState.cut_silences, true);
  }
  if (typeof uiState.pause_for_review === "boolean") {
    setSwitch("pipe-pause-review", uiState.pause_for_review, true);
  }
  if (typeof uiState.auto_post === "boolean") {
    setSwitch("pipe-auto-post", uiState.auto_post, true);
  }
  if (Array.isArray(uiState.platforms)) {
    const set = new Set(uiState.platforms);
    setSwitch("pipe-plat-tiktok", set.has("tiktok"), true);
    setSwitch("pipe-plat-youtube", set.has("youtube"), true);
    setSwitch("pipe-plat-instagram", set.has("instagram"), true);
    setSwitch("pipe-plat-buffer", set.has("buffer"), true);
  }
  if (typeof uiState.publish_every === "string" && hasSelectOption("pipe-publish-every", uiState.publish_every)) {
    setSelectValue("pipe-publish-every", uiState.publish_every, true);
  }
  if (typeof uiState.advanced_open === "boolean") {
    setAdvancedAccordionOpen(uiState.advanced_open);
  }
  if (typeof uiState.ai_instructions === "string" && $("pipe-ai-instructions")) {
    $("pipe-ai-instructions").value = uiState.ai_instructions;
  }
  if (typeof uiState.min_face_seconds === "number" && Number.isFinite(uiState.min_face_seconds)) {
    setStepper("pipe-min-face-seconds", Math.max(0, Math.min(60, uiState.min_face_seconds)), true);
  }
  if (Array.isArray(uiState.face_refs)) {
    selectedFaceRefs = new Set(uiState.face_refs.filter((s) => typeof s === "string" && s.trim()));
  }
  if (typeof uiState.pipeline_stage_tab === "string") {
    setStageTabVisual(uiState.pipeline_stage_tab);
  }

  // Always keep transient per-run inputs clean on fresh startup
  $("pipe-sources").value = "";
  $("pipe-only").value = "";
  $("pipe-time-range").value = "";
  setSwitch("pipe-force", false, true);
  updateQueueCounter();
  syncCountModeUI();
  syncAiInstructionsLocale();
  syncAiInstructionsClearBtn();
}

export function resetPipelineUiControls(boot) {
  selectedFaceRefs.clear();
  hydratePipeline(boot, { skipStageLoad: true });
  setAdvancedAccordionOpen(false);
  setStageTabVisual("split");
  setSwitch("pipe-pause-review", false, true);
  setSwitch("pipe-plat-tiktok", true, true);
  setSwitch("pipe-plat-youtube", false, true);
  setSwitch("pipe-plat-instagram", false, true);
  setSwitch("pipe-plat-buffer", Boolean(boot?.config?.buffer?.enabled ?? false), true);
  $("pipe-sources").value = "";
  $("pipe-only").value = "";
  $("pipe-time-range").value = "";
  if ($("pipe-ai-instructions")) {
    $("pipe-ai-instructions").value = String(boot?.config?.clips?.ai_instructions || "").trim();
  }
  setStepper("pipe-min-face-seconds", Math.max(0, Number(boot?.config?.clips?.min_face_seconds ?? 0)), true);
  setSwitch("pipe-force", false, true);
  updateQueueCounter();
  syncCountModeUI();
  syncAiInstructionsLocale();
  syncAiInstructionsClearBtn();
}

export function applyProfileDefaultsToForm(profile) {
  if (!profile) return;
  if (profile.layout) setLayoutPill(profile.layout);
  if (profile.split_preset) setSelectValue("pipe-split-preset", profile.split_preset);
  if (profile.lang) {
    setSelectValue("pipe-lang", profile.lang);
    syncAiInstructionsLocale();
  }
  if (profile.mode) setSelectValue("pipe-mode", profile.mode);
  if (profile.audio) {
    setSwitch("pipe-normalize", Boolean(profile.audio.normalize ?? true));
    setSwitch("pipe-cut-silences", Boolean(profile.audio.cut_silences ?? false));
  }
}

export function renderPipelinePlatformDots(platforms) {
  if (!platforms) return;
  for (const key of ["tiktok", "youtube", "instagram", "buffer"]) {
    const dot = $(`pipe-dot-${key}`);
    if (!dot) continue;
    const connected = Boolean(platforms[key]?.connected);
    dot.className = `status-dot${connected ? " is-ok" : ""}`;
    dot.title = platforms[key]?.detail || platforms[key]?.label || key;
  }
}

export function updatePipelineWorkspaceBadges(workspace) {
  if (!workspace) return;
  $("pipe-cached-pill").hidden = !workspace.source_exists;
}

function syncCountModeUI() {
  const isAuto = getSelectValue("pipe-count-mode") === "auto";
  $("pipe-clips-count-label").textContent = isAuto ? "Max clips" : "Fixed clips";
  $("pipe-score-wrap").classList.toggle("is-dimmed", !isAuto);
}

function updateQueueCounter() {
  const lines = ($("pipe-sources")?.value || "")
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter((s) => s && !s.startsWith("#"));
  $("pipe-queue-pill").textContent = `${lines.length} queued`;
}

function appendSourcesToQueue(paths) {
  const box = $("pipe-sources");
  const existing = box.value
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean);
  let added = 0;
  for (const p of paths) {
    if (p && !existing.includes(p)) {
      existing.push(p);
      added++;
    }
  }
  box.value = existing.join("\n");
  updateQueueCounter();
  return added;
}

// ---------------------------------------------------------------------------
// Warm Inline Multi-File Picker
// ---------------------------------------------------------------------------
function updatePickedButton() {
  const btn = $("fp-add-selected-btn");
  btn.hidden = pickedFiles.size === 0;
  btn.textContent = `Add Selected (${pickedFiles.size})`;
}

async function loadFileBrowser(path = null) {
  const q = path ? `?path=${encodeURIComponent(path)}` : "";
  try {
    const data = await api(`/api/fs/browse${q}`);
    currentBrowsePath = data.path;
    pickedFiles.clear();
    updatePickedButton();

    $("fp-current-path").textContent = data.path;
    $("fp-up-btn").disabled = !data.parent;
    $("fp-up-btn").dataset.parent = data.parent || "";

    const quickBar = $("fp-quick-dirs");
    quickBar.innerHTML = "";
    for (const qd of data.quick_dirs || []) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "btn btn-secondary btn-xs";
      b.textContent = qd.label;
      b.addEventListener("click", () => loadFileBrowser(qd.path));
      quickBar.appendChild(b);
    }

    const list = $("fp-entries");
    list.innerHTML = "";
    if (!data.entries.length) {
      list.innerHTML = `<div class="empty-box" style="padding: 16px;">No folders or video files in this directory.</div>`;
      return;
    }

    for (const entry of data.entries) {
      const row = document.createElement("button");
      row.type = "button";
      row.className = "fp-row";
      if (entry.kind === "dir") {
        row.innerHTML = `<span>[Folder] ${escapeHtml(entry.name)}</span><span class="dim-text" style="font-size: 11.5px;">Open</span>`;
        row.addEventListener("click", () => loadFileBrowser(entry.path));
      } else {
        row.innerHTML = `<span>${escapeHtml(entry.name)}</span><span class="mono dim-text" style="font-size: 11.5px;">${formatBytes(entry.bytes)}</span>`;
        row.addEventListener("click", () => {
          if (pickedFiles.has(entry.path)) {
            pickedFiles.delete(entry.path);
            row.classList.remove("is-picked");
          } else {
            pickedFiles.add(entry.path);
            row.classList.add("is-picked");
          }
          updatePickedButton();
        });
        row.addEventListener("dblclick", () => {
          const n = appendSourcesToQueue([entry.path]);
          if (n) toast(`Added ${entry.name}`, "ok");
        });
      }
      list.appendChild(row);
    }
  } catch (err) {
    toast(err.message, "err");
  }
}

// ---------------------------------------------------------------------------
// 5-Step Progress Tracker & 9:16 Preview Stage
// ---------------------------------------------------------------------------
const STEP_INDEX = { download: 1, transcribe: 2, find: 3, render: 4, publish: 5 };

export function updatePipelineRunnerUI(state) {
  const running = Boolean(state.running);
  $("pipe-run-btn").disabled = running;
  $("pipe-stop-btn").disabled = !running;
  $("pipe-preview-btn").disabled = running;
  $("pipe-single-steps-btn").disabled = running;

  const completed = new Set(state.completed_steps || []);
  document.querySelectorAll("#pipe-step-tracker .step-item").forEach((el) => {
    const step = el.dataset.stepNode;
    el.classList.toggle("is-active", running && state.active_step === step);
    el.classList.toggle("is-done", completed.has(step));
  });

  const fill = $("pipe-progress-fill");
  fill.classList.toggle("is-done", !running && state.status === "done");
  if (!running && state.status === "done") {
    fill.style.width = "100%";
  } else if (running) {
    const activeIdx = STEP_INDEX[state.active_step] || Math.max(1, completed.size + 1);
    const pct = Math.min(94, Math.max(10, ((activeIdx - 0.45) / 5) * 100));
    fill.style.width = `${pct}%`;
  } else if (state.status === "idle") {
    fill.style.width = "0%";
  }

  const batchPill = $("pipe-batch-pill");
  if (state.batch_total > 1) {
    batchPill.hidden = false;
    batchPill.textContent = `Batch ${state.batch_current}/${state.batch_total}`;
  } else {
    batchPill.hidden = true;
  }
}

export async function switchPipelineStageTab(tab) {
  activeStageTab = tab;
  showingSourceGrid = false;
  document.querySelectorAll("#pipe-stage-tabs .pill-opt").forEach((b) => {
    b.classList.toggle("is-active", b.dataset.stageTab === tab);
  });
  await loadStageContent();
}

export async function loadStageContent(ctx) {
  const emptyBox = $("pipe-stage-empty");
  const img = $("pipe-stage-img");
  const recentGrid = $("pipe-recent-grid");
  const srcGridBtn = $("pipe-source-grid-btn");

  if (activeStageTab === "recent") {
    srcGridBtn.hidden = true;
    img.hidden = true;
    try {
      const data = await api("/api/clips/rendered");
      const clips = (data.clips || []).slice(0, 6);
      if (!clips.length) {
        recentGrid.hidden = true;
        emptyBox.hidden = false;
        return;
      }
      emptyBox.hidden = true;
      recentGrid.hidden = false;
      recentGrid.innerHTML = "";
      for (const c of clips) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "recent-mini-card";
        const thumb = c.cover_filename
          ? `<img class="recent-mini-thumb" src="/api/media/output/${encodeURIComponent(c.cover_filename)}?t=${Math.floor(c.mtime)}" alt="" />`
          : `<div class="recent-mini-thumb"></div>`;
        btn.innerHTML = `
          ${thumb}
          <div style="min-width: 0;">
            <div style="font-weight: 600; font-size: 12.5px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">${escapeHtml(c.post_title || c.stem)}</div>
            <div class="mono dim-text" style="font-size: 11px;">${c.duration ? `${c.duration.toFixed(1)}s` : formatBytes(c.bytes)}</div>
          </div>
        `;
        btn.addEventListener("click", () => {
          if (ctx) ctx.navigate("clips", { selectStem: c.stem });
        });
        recentGrid.appendChild(btn);
      }
    } catch {
      recentGrid.hidden = true;
      emptyBox.hidden = false;
    }
    return;
  }

  recentGrid.hidden = true;
  try {
    const info = await api("/api/preview/split");
    const avail = info.available || {};
    srcGridBtn.hidden = !(activeStageTab === "split" && avail.source?.exists);
    srcGridBtn.textContent = showingSourceGrid ? "Show 9:16 Output" : "Source Grid";

    let kind = activeStageTab === "safezone" ? "safezone" : showingSourceGrid ? "source" : "output";
    const canShow = Boolean(avail[kind]?.exists) || (kind === "safezone" && Boolean(avail.output?.exists));
    if (!canShow) {
      img.hidden = true;
      emptyBox.hidden = false;
      return;
    }
    const layout = encodeURIComponent(selectedLayout || "smart_split");
    img.src = `/api/media/preview/${kind}?layout=${layout}&t=${Date.now()}`;
    img.hidden = false;
    emptyBox.hidden = true;
  } catch {
    img.hidden = true;
    emptyBox.hidden = false;
  }
}

// ---------------------------------------------------------------------------
// Init & Event Listeners
// ---------------------------------------------------------------------------
export function initPipelineView(ctx) {
  $("pipe-sources").addEventListener("input", updateQueueCounter);

  // Drag-and-drop local files support
  $("pipe-sources").addEventListener("dragover", (e) => {
    e.preventDefault();
  });
  $("pipe-sources").addEventListener("drop", (e) => {
    const uriList = e.dataTransfer?.getData("text/uri-list") || "";
    if (!uriList) return;
    e.preventDefault();
    const paths = uriList
      .split(/\r?\n/)
      .map((u) => u.trim())
      .filter((u) => u.startsWith("file://"))
      .map((u) => decodeURIComponent(u.replace(/^file:\/\//, "")));
    if (paths.length) {
      const added = appendSourcesToQueue(paths);
      if (added) toast(`Added ${added} file(s)`, "ok");
    }
  });

  $("pipe-clear-queue-btn").addEventListener("click", () => {
    $("pipe-sources").value = "";
    updateQueueCounter();
  });

  $("pipe-add-files-btn").addEventListener("click", () => {
    const drawer = $("pipe-file-drawer");
    drawer.hidden = !drawer.hidden;
    if (!drawer.hidden) loadFileBrowser(currentBrowsePath);
  });
  $("fp-close-btn").addEventListener("click", () => {
    $("pipe-file-drawer").hidden = true;
  });
  $("fp-up-btn").addEventListener("click", () => {
    const p = $("fp-up-btn").dataset.parent;
    if (p) loadFileBrowser(p);
  });
  $("fp-add-selected-btn").addEventListener("click", () => {
    const added = appendSourcesToQueue(Array.from(pickedFiles));
    pickedFiles.clear();
    updatePickedButton();
    document.querySelectorAll("#fp-entries .fp-row.is-picked").forEach((r) => r.classList.remove("is-picked"));
    if (added) toast(`Added ${added} video file(s)`, "ok");
  });

  // Layout pills
  document.querySelectorAll("#pipe-layout-pills .pill-opt").forEach((btn) => {
    btn.addEventListener("click", () => {
      setLayoutPill(btn.dataset.layout);
      updateUiState({ layout: btn.dataset.layout });
    });
  });

  // Core recurring Pipeline controls -> debounced UI state persistence
  $("pipe-mode").addEventListener("change", (e) => updateUiState({ mode: e.detail.value }));
  $("pipe-lang").addEventListener("change", (e) => {
    syncAiInstructionsLocale();
    updateUiState({ lang: e.detail.value });
  });
  $("pipe-max-clips").addEventListener("change", (e) =>
    updateUiState({ max_clips: Math.max(1, Math.round(Number(e.detail.value) || 8)) })
  );
  $("pipe-split-preset").addEventListener("change", (e) => updateUiState({ split_preset: e.detail.value }));
  $("pipe-publish-every").addEventListener("change", (e) => updateUiState({ publish_every: e.detail.value }));
  $("pipe-normalize").addEventListener("change", (e) => updateUiState({ normalize_audio: Boolean(e.detail.value) }));
  $("pipe-cut-silences").addEventListener("change", (e) => updateUiState({ cut_silences: Boolean(e.detail.value) }));
  $("pipe-pause-review").addEventListener("change", (e) => updateUiState({ pause_for_review: Boolean(e.detail.value) }));
  $("pipe-auto-post").addEventListener("change", (e) => updateUiState({ auto_post: Boolean(e.detail.value) }));
  for (const id of ["pipe-plat-tiktok", "pipe-plat-youtube", "pipe-plat-instagram", "pipe-plat-buffer"]) {
    $(id).addEventListener("change", () => updateUiState({ platforms: getSelectedPlatformsFromPipeline() }));
  }

  // Min score slider live readout
  $("pipe-min-score").addEventListener("input", (e) => {
    const val = Number(e.detail.value);
    $("pipe-min-score-badge").textContent = val.toFixed(1);
    updateUiState({ min_score: val });
  });
  $("pipe-count-mode").addEventListener("change", (e) => {
    syncCountModeUI();
    updateUiState({ count_mode: e.detail.value });
  });

  // Collapsible Advanced & Audio accordion (closed by default)
  $("pipe-adv-toggle").addEventListener("click", () => {
    const open = $("pipe-adv-body").hidden;
    setAdvancedAccordionOpen(open);
    updateUiState({ advanced_open: open });
  });

  // Custom AI clip instructions (persisted in workspace/ui_state.json, never mutates config.json)
  $("pipe-ai-instructions")?.addEventListener("input", (e) => {
    syncAiInstructionsClearBtn();
    updateUiState({ ai_instructions: e.target.value.trim() });
  });
  $("pipe-ai-instructions-clear")?.addEventListener("click", () => {
    const input = $("pipe-ai-instructions");
    if (!input) return;
    input.value = "";
    syncAiInstructionsClearBtn();
    updateUiState({ ai_instructions: "" }, { immediate: true });
    input.focus();
  });
  $("pipe-min-face-seconds")?.addEventListener("change", (e) => {
    const val = Math.max(0, Math.min(60, Number(e.detail.value) || 0));
    updateUiState({ min_face_seconds: val });
  });

  // Reference Photos (Face ID) upload controls
  $("pipe-face-ref-pick-btn")?.addEventListener("click", () => {
    $("pipe-face-ref-file")?.click();
  });
  $("pipe-face-ref-file")?.addEventListener("change", (e) => {
    const file = e.target.files?.[0] || null;
    pendingFaceRefFile = file;
    const pickBtn = $("pipe-face-ref-pick-btn");
    if (pickBtn) {
      pickBtn.textContent = file ? file.name : t("face_refs_choose_photo", currentPipeLang());
    }
  });
  $("pipe-face-ref-add-btn")?.addEventListener("click", async () => {
    const lang = currentPipeLang();
    const nameInput = $("pipe-face-ref-name");
    const fileInput = $("pipe-face-ref-file");
    const pickBtn = $("pipe-face-ref-pick-btn");
    const addBtn = $("pipe-face-ref-add-btn");
    const name = (nameInput?.value || "").trim();
    if (!name) {
      toast(t("face_refs_err_name", lang), "err");
      nameInput?.focus();
      return;
    }
    if (!pendingFaceRefFile) {
      toast(t("face_refs_err_file", lang), "err");
      return;
    }
    if (pendingFaceRefFile.size > 10 * 1024 * 1024) {
      toast(t("face_refs_err_size", lang), "err");
      return;
    }
    if (addBtn) {
      addBtn.disabled = true;
      addBtn.textContent = t("face_refs_adding_btn", lang);
    }
    try {
      const dataUrl = await readFileAsDataUrl(pendingFaceRefFile);
      const res = await api("/api/face-refs", {
        method: "POST",
        body: {
          name,
          filename: pendingFaceRefFile.name,
          image_base64: dataUrl,
        },
      });
      if (res?.item) {
        savedFaceRefs.push(res.item);
        renderFaceRefsList();
      } else {
        await loadFaceRefs();
      }
      if (nameInput) nameInput.value = "";
      if (fileInput) fileInput.value = "";
      pendingFaceRefFile = null;
      if (pickBtn) pickBtn.textContent = t("face_refs_choose_photo", currentPipeLang());
      toast(t("face_refs_toast_added", currentPipeLang(), { name: res?.item?.name || name }), "ok");
    } catch (err) {
      toast(err.message, "err");
    } finally {
      if (addBtn) {
        addBtn.disabled = false;
        addBtn.textContent = t("face_refs_add_btn", currentPipeLang());
      }
    }
  });

  // Surgical Whisper model persistence (workspace/config.local.json + ui_state.json)
  $("pipe-whisper-model").addEventListener("change", async (e) => {
    try {
      const model = e.detail.value;
      updateUiState({ whisper_model: model });
      await api("/api/config/whisper", { method: "POST", body: { model } });
      toast(`Whisper model updated to ${model}`, "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // Runner start helpers
  const launchJob = async (overrides, msg) => {
    try {
      const payload = getPipelineFormPayload(overrides);
      await api("/api/runner/start", { method: "POST", body: payload });
      ctx.expandConsole();
      toast(msg, "info");
    } catch (err) {
      toast(err.message, "err");
    }
  };

  $("pipe-run-btn").addEventListener("click", () => launchJob({ step: "all" }, "Pipeline started"));
  $("pipe-stop-btn").addEventListener("click", async () => {
    await api("/api/runner/stop", { method: "POST" });
    toast("Stopping active run...", "info");
  });

  const triggerSplitPreview = () =>
    launchJob({ preview_split: true, safe_zone: true }, "Generating split & safe-zone preview");

  $("pipe-preview-btn").addEventListener("click", triggerSplitPreview);
  $("pipe-empty-preview-btn").addEventListener("click", triggerSplitPreview);

  bindActionMenu("pipe-single-steps-btn", SINGLE_STEP_ITEMS, (step) => {
    launchJob({ step }, `Started step: ${step}`);
  });

  // 9:16 Stage Tabs
  document.querySelectorAll("#pipe-stage-tabs .pill-opt").forEach((btn) => {
    btn.addEventListener("click", () => {
      setStageTabVisual(btn.dataset.stageTab);
      updateUiState({ pipeline_stage_tab: activeStageTab });
      loadStageContent(ctx);
    });
  });

  $("pipe-source-grid-btn").addEventListener("click", () => {
    showingSourceGrid = !showingSourceGrid;
    loadStageContent(ctx);
  });

  $("pipe-stage-regen-btn").addEventListener("click", () => {
    if (activeStageTab === "recent") {
      loadStageContent(ctx);
    } else {
      triggerSplitPreview();
    }
  });
}
