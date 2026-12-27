// View 3: Clips — Output Gallery, 9:16 HTML5 Video Player, External Player Fallback & Live Copy Editor.

import { $, api, toast, formatBytes, escapeHtml } from "./api.js?v=20261227";
import { getPipelineFormPayload, getSelectedPlatformsFromPipeline } from "./pipeline.js?v=20261227";
import { updateUiState } from "./ui_state.js?v=20261227";

let clips = [];
let selectedStem = null;
let mediaKind = "video"; // video | cover
let activePlat = "tiktok";
let videoEl = null;
const VALID_CLIP_PLATS = new Set(["tiktok", "youtube", "instagram", "buffer"]);

function setClipsPreviewPlatformVisual(plat) {
  const clean = VALID_CLIP_PLATS.has(plat) ? plat : "tiktok";
  activePlat = clean;
  document.querySelectorAll("#clips-plat-tabs .pill-opt").forEach((b) => {
    b.classList.toggle("is-active", b.dataset.platPreview === clean);
  });
}

export function hydrateClipsUiState(uiState = {}) {
  if (typeof uiState?.clips_preview_platform === "string" && VALID_CLIP_PLATS.has(uiState.clips_preview_platform)) {
    setClipsPreviewPlatformVisual(uiState.clips_preview_platform);
  }
}

export function resetClipsUiControls() {
  setClipsPreviewPlatformVisual("tiktok");
  updateCharCounter();
  const clip = getSelected();
  if (clip) renderFormattedPreview(clip);
}

export async function refreshClipsView(opts = {}, ctx) {
  try {
    const data = await api("/api/clips/rendered");
    clips = data.clips || [];
    $("clips-count-pill").textContent = `${clips.length} rendered clip${clips.length === 1 ? "" : "s"}`;
    ctx?.setNavBadge("clips", clips.length);

    if (opts.selectStem && clips.some((c) => c.stem === opts.selectStem)) {
      selectedStem = opts.selectStem;
    } else if (!selectedStem || !clips.some((c) => c.stem === selectedStem)) {
      selectedStem = clips[0]?.stem || null;
    }

    renderGallery();
    selectClip(selectedStem);
  } catch (err) {
    toast(err.message, "err");
  }
}

function getSelected() {
  return clips.find((c) => c.stem === selectedStem) || null;
}

function renderGallery() {
  const host = $("clips-gallery");
  host.innerHTML = "";
  if (!clips.length) {
    host.innerHTML = `<div class="empty-box" style="grid-column: 1 / -1;">No MP4 files in output/ yet.</div>`;
    return;
  }

  for (const c of clips) {
    const card = document.createElement("button");
    card.type = "button";
    card.className = `clip-gallery-card${c.stem === selectedStem ? " is-selected" : ""}`;
    const coverHtml = c.cover_filename
      ? `<img src="/api/media/output/${encodeURIComponent(c.cover_filename)}?t=${Math.floor(c.mtime)}" alt="" />`
      : "";
    card.innerHTML = `
      <div class="clip-card-cover">
        ${coverHtml}
        ${c.duration ? `<span class="clip-card-dur mono">${c.duration.toFixed(1)}s</span>` : ""}
      </div>
      <div class="clip-card-body">
        <div class="clip-card-title">${escapeHtml(c.post_title || c.title || c.stem)}</div>
        <div class="clip-card-sub mono">#${String(c.index).padStart(2, "0")}  ${formatBytes(c.bytes)}</div>
      </div>
    `;
    card.addEventListener("click", () => selectClip(c.stem));
    host.appendChild(card);
  }
}

function selectClip(stem) {
  selectedStem = stem;
  renderGallery();
  const clip = getSelected();

  const hasClip = Boolean(clip);
  $("clips-empty-box").hidden = hasClip;
  $("clips-ext-player-btn").disabled = !hasClip;
  $("clips-quick-publish-btn").disabled = !hasClip;
  $("clips-save-copy-btn").disabled = !hasClip;
  $("clips-regen-one-btn").disabled = !hasClip;

  if (!clip) {
    $("clips-player-title").textContent = "No clip selected";
    $("clips-media-toggle").hidden = true;
    videoEl.pause();
    videoEl.hidden = true;
    $("clips-cover-img").hidden = true;
    $("clips-formatted-preview").textContent = "Select a rendered clip to preview platform formatting.";
    return;
  }

  $("clips-player-title").textContent = clip.filename;
  $("clips-media-toggle").hidden = !clip.cover_filename;
  if (!clip.cover_filename) mediaKind = "video";
  syncPlayerMedia(clip);

  $("clips-hook").value = clip.hook || "";
  $("clips-post-title").value = clip.post_title || "";
  $("clips-description").value = clip.description || "";
  $("clips-hashtags").value = (clip.hashtags || []).join(" ");
  updateCharCounter();
  renderFormattedPreview(clip);
}

function syncPlayerMedia(clip) {
  document.querySelectorAll("#clips-media-toggle .pill-opt").forEach((b) => {
    b.classList.toggle("is-active", b.dataset.mediaKind === mediaKind);
  });

  const img = $("clips-cover-img");
  if (mediaKind === "cover" && clip.cover_filename) {
    videoEl.pause();
    videoEl.hidden = true;
    img.hidden = false;
    img.src = `/api/media/output/${encodeURIComponent(clip.cover_filename)}?t=${Math.floor(clip.mtime)}`;
  } else {
    img.hidden = true;
    videoEl.hidden = false;
    const url = `/api/media/output/${encodeURIComponent(clip.filename)}?t=${Math.floor(clip.mtime)}`;
    if (videoEl.dataset.loadedUrl !== url) {
      videoEl.dataset.loadedUrl = url;
      videoEl.src = url;
      videoEl.load();
    }
  }
}

function updateCharCounter() {
  const limit = activePlat === "youtube" ? 5000 : 2200;
  const combined = [$("clips-post-title").value.trim(), $("clips-description").value.trim(), $("clips-hashtags").value.trim()]
    .filter(Boolean)
    .join("\n");
  $("clips-char-counter").textContent = `${combined.length} / ${limit}`;
}

function renderFormattedPreview(clip) {
  const box = $("clips-formatted-preview");
  if (!clip) return;
  const p = clip.previews?.[activePlat];
  if (!p) {
    box.textContent = clip.caption || "";
    return;
  }
  const parts = [];
  if (p.title) parts.push(`Title (${p.title.length}/100):\n${p.title}`);
  if (p.caption) parts.push(`Caption (${p.caption.length}/2200):\n${p.caption}`);
  else if (p.description) parts.push(`Description:\n${p.description}`);
  if (p.tags?.length) parts.push(`Tags:\n${p.tags.join(", ")}`);
  box.textContent = parts.join("\n\n");
}

export function toggleClipsVideoPlayback() {
  if (!videoEl || videoEl.hidden || !videoEl.src) return;
  if (videoEl.paused) videoEl.play().catch(() => {});
  else videoEl.pause();
}

export function initClipsView(ctx) {
  videoEl = $("clips-video");

  $("clips-refresh-btn").addEventListener("click", () => refreshClipsView({}, ctx));

  document.querySelectorAll("#clips-media-toggle .pill-opt").forEach((btn) => {
    btn.addEventListener("click", () => {
      mediaKind = btn.dataset.mediaKind;
      const clip = getSelected();
      if (clip) syncPlayerMedia(clip);
    });
  });

  // Linux codec fallback: Open External Player
  $("clips-ext-player-btn").addEventListener("click", async () => {
    const clip = getSelected();
    if (!clip) return;
    try {
      await api("/api/system/open-player", { method: "POST", body: { filename: clip.filename } });
      toast(`Opened ${clip.filename} in external player`, "info");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  for (const id of ["clips-post-title", "clips-description", "clips-hashtags"]) {
    $(id).addEventListener("input", updateCharCounter);
  }

  document.querySelectorAll("#clips-plat-tabs .pill-opt").forEach((btn) => {
    btn.addEventListener("click", () => {
      setClipsPreviewPlatformVisual(btn.dataset.platPreview);
      updateUiState({ clips_preview_platform: activePlat });
      updateCharCounter();
      const clip = getSelected();
      if (clip) renderFormattedPreview(clip);
    });
  });

  $("clips-save-copy-btn").addEventListener("click", async () => {
    const clip = getSelected();
    if (!clip) return;
    try {
      const res = await api(`/api/clips/rendered/${encodeURIComponent(clip.stem)}/metadata`, {
        method: "POST",
        body: {
          hook: $("clips-hook").value,
          post_title: $("clips-post-title").value,
          description: $("clips-description").value,
          hashtags: $("clips-hashtags").value,
        },
      });
      clip.hook = res.hook;
      clip.post_title = res.post_title;
      clip.description = res.description;
      clip.hashtags = res.hashtags;
      clip.caption = res.caption;
      clip.previews = res.previews;
      renderGallery();
      renderFormattedPreview(clip);
      toast("Copy saved to .post.json & .txt", "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("clips-regen-one-btn").addEventListener("click", async () => {
    const clip = getSelected();
    if (!clip) return;
    try {
      toast("Regenerating copy...", "info");
      const res = await api(`/api/clips/rendered/${encodeURIComponent(clip.stem)}/regenerate-copy`, { method: "POST" });
      clip.post_title = res.post_title;
      clip.description = res.description;
      clip.hashtags = res.hashtags;
      clip.caption = res.caption;
      clip.previews = res.previews;
      selectClip(clip.stem);
      toast("Copy regenerated", "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("clips-regen-covers-btn").addEventListener("click", async () => {
    try {
      await api("/api/runner/start", { method: "POST", body: getPipelineFormPayload({ step: "cover", omit_urls: true }) });
      ctx.expandConsole();
      toast("Regenerating covers", "info");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("clips-regen-all-copy-btn").addEventListener("click", async () => {
    try {
      await api("/api/runner/start", { method: "POST", body: getPipelineFormPayload({ step: "copy", omit_urls: true }) });
      ctx.expandConsole();
      toast("Regenerating social copy for all clips", "info");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // Quick Enqueue / Publish for selected clip
  $("clips-quick-publish-btn").addEventListener("click", async () => {
    const clip = getSelected();
    if (!clip) return;
    const plats = getSelectedPlatformsFromPipeline();
    const targetPlatforms = plats.length ? plats : ["tiktok"];
    try {
      const payload = getPipelineFormPayload({
        step: "publish",
        platforms: targetPlatforms,
        only: String(clip.index),
        omit_urls: true,
      });
      await api("/api/runner/start", { method: "POST", body: payload });
      ctx.expandConsole();
      ctx.navigate("publish");
      toast(`Enqueuing clip #${clip.index} for ${targetPlatforms.join(", ")}`, "info");
    } catch (err) {
      toast(err.message, "err");
    }
  });
}
