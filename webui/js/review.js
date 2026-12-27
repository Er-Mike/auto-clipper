// View 2: Review — Full Clip Review & Transcript Correction Studio (inline, zero popups).

import { $, api, toast, formatClock, bindInlineConfirm, escapeHtml } from "./api.js?v=20261227";
import {
  setSelectOptions,
  getSelectValue,
  initSwitches,
  getSwitch,
  getStepper,
} from "./components.js?v=20261227";
import { getPipelineFormPayload } from "./pipeline.js?v=20261227";

let targets = [];
let activeTarget = null;
let bundle = null;
let selectedIdx = null; // 1-based _index
let wordEdits = {}; // indexStr -> edited transcript
let reviewVideo = null;

export async function refreshReviewView(ctx) {
  try {
    const res = await api("/api/review/workspaces");
    targets = res.targets || [];
    const wrap = $("rev-ws-wrap");
    wrap.hidden = targets.length <= 1;

    if (targets.length) {
      if (!activeTarget || !targets.some((t) => t.workspace === activeTarget.workspace)) {
        activeTarget = targets[0];
      }
      setSelectOptions(
        "rev-workspace-select",
        targets.map((t) => ({ value: t.workspace, label: t.label })),
        activeTarget.workspace
      );
      await loadBundle(ctx);
    } else {
      activeTarget = null;
      bundle = null;
      selectedIdx = null;
      renderClipList();
      syncEmptyOrInspector();
      $("rev-summary-pill").textContent = "0 clips detected";
    }
  } catch (err) {
    toast(err.message, "err");
  }
}

async function loadBundle(ctx) {
  if (!activeTarget) return;
  const q = `?workspace=${encodeURIComponent(activeTarget.workspace)}&stem_prefix=${encodeURIComponent(activeTarget.stem_prefix || "")}`;
  bundle = await api(`/api/review/bundle${q}`);
  wordEdits = {};
  $("rev-revert-words-btn").hidden = !bundle.has_words_backup;
  updateSummaryPill(ctx);
  renderClipList();

  const clips = bundle.clips || [];
  const keep = clips.some((c) => c._index === selectedIdx) ? selectedIdx : clips[0]?._index ?? null;
  selectClip(keep);
}

function updateSummaryPill(ctx) {
  const clips = bundle?.clips || [];
  const approved = clips.filter((c) => c.enabled !== false).length;
  $("rev-summary-pill").textContent = `${approved} / ${clips.length} approved`;
  ctx?.setNavBadge("review", clips.length);
}

function getSelectedClip() {
  return (bundle?.clips || []).find((c) => c._index === selectedIdx) || null;
}

function renderClipList(ctx) {
  const list = $("rev-clip-list");
  list.innerHTML = "";
  const clips = bundle?.clips || [];
  if (!clips.length) {
    list.innerHTML = `<div class="empty-box" style="padding: 20px;">No clips in workspace/clips.json.</div>`;
    return;
  }

  for (const clip of clips) {
    const item = document.createElement("div");
    const enabled = clip.enabled !== false;
    item.className = `review-clip-item${clip._index === selectedIdx ? " is-selected" : ""}${enabled ? "" : " is-rejected"}`;

    const sw = document.createElement("button");
    sw.type = "button";
    sw.className = "ui-switch is-sm tone-sage";
    sw.setAttribute("role", "switch");
    sw.setAttribute("aria-checked", String(enabled));
    sw.title = "Approve or skip clip";
    sw.addEventListener("change", (e) => {
      clip.enabled = Boolean(e.detail.value);
      item.classList.toggle("is-rejected", !clip.enabled);
      updateSummaryPill(ctx);
    });

    const info = document.createElement("div");
    info.className = "review-clip-info";
    info.innerHTML = `
      <div class="review-clip-top">
        <span class="mono dim-text" style="font-size: 11.5px;">#${String(clip._index).padStart(2, "0")}</span>
        <span class="pill-badge tone-amber mono" style="height: 20px; padding: 0 7px; font-size: 11.5px;">${Number(clip.score || 0).toFixed(1)}</span>
      </div>
      <div class="review-clip-title">${escapeHtml(clip.title || `clip_${clip._index}`)}</div>
      <div class="review-clip-time mono">${escapeHtml(clip.start)} - ${escapeHtml(clip.end)} (${Number(clip._duration || 0).toFixed(1)}s)</div>
    `;

    item.appendChild(sw);
    item.appendChild(info);
    item.addEventListener("click", (e) => {
      if (e.target === sw || sw.contains(e.target)) return;
      commitInspectorFields();
      selectClip(clip._index);
    });
    list.appendChild(item);
  }
  initSwitches(list);
}

function syncEmptyOrInspector() {
  const clip = getSelectedClip();
  $("rev-empty-state").hidden = Boolean(clip);
  $("rev-inspector-content").hidden = !clip;
  if (!clip && reviewVideo) {
    reviewVideo.pause();
    $("rev-video-wrap").hidden = true;
  }
}

function selectClip(idx) {
  selectedIdx = idx;
  renderClipList();
  syncEmptyOrInspector();
  const clip = getSelectedClip();
  if (!clip) return;

  $("rev-active-heading").textContent = `Clip #${String(clip._index).padStart(2, "0")}  ${clip.title || ""}`;
  $("rev-duration-badge").textContent = `${Number(clip._duration || 0).toFixed(1)}s`;

  updateFilmstrip(clip);

  $("rev-start-ts").value = clip.start || "";
  $("rev-end-ts").value = clip.end || "";

  const txt = wordEdits[String(clip._index)] ?? clip._transcript ?? "";
  $("rev-transcript").value = txt;
  updateWordCount(txt);

  $("rev-slug").value = clip.title || "";
  $("rev-cover").value = clip.cover || "";
  $("rev-hook").value = clip.hook || "";
  $("rev-post-title").value = clip.post_title || "";
  $("rev-description").value = clip.description || "";
  $("rev-hashtags").value = (clip.hashtags || []).join(" ");
  updateCaptionLength();

  // If inline segment video is open, seek to new clip start
  if (!$("rev-video-wrap").hidden && bundle?.has_source) {
    loadSegmentPlayer(clip, false);
  }
}

function updateFilmstrip(clip) {
  if (!bundle?.has_source) return;
  const startS = Number(clip._start_sec || 0);
  const endS = Number(clip._end_sec || startS + 1);
  const midS = (startS + endS) / 2;
  const wsEnc = encodeURIComponent(bundle.workspace);

  $("rev-thumb-start").src = `/api/review/frame?workspace=${wsEnc}&sec=${Math.max(0, startS + 0.15).toFixed(2)}`;
  $("rev-thumb-mid").src = `/api/review/frame?workspace=${wsEnc}&sec=${midS.toFixed(2)}`;
  $("rev-thumb-end").src = `/api/review/frame?workspace=${wsEnc}&sec=${Math.max(startS, endS - 0.25).toFixed(2)}`;

  $("rev-tag-start").textContent = `Start ${formatClock(startS)}`;
  $("rev-tag-mid").textContent = `Mid ${formatClock(midS)}`;
  $("rev-tag-end").textContent = `End ${formatClock(endS)}`;
}

function loadSegmentPlayer(clip, autoplay = true) {
  if (!bundle?.has_source || !reviewVideo) {
    toast("source.mp4 not available in workspace", "err");
    return;
  }
  $("rev-video-wrap").hidden = false;
  const url = `/api/media/source?workspace=${encodeURIComponent(bundle.workspace)}`;
  const seekAndPlay = () => {
    try {
      reviewVideo.currentTime = Number(clip._start_sec || 0);
      if (autoplay) reviewVideo.play().catch(() => {});
    } catch {
      // ignore if metadata pending
    }
  };
  if (reviewVideo.dataset.loadedUrl !== url) {
    reviewVideo.dataset.loadedUrl = url;
    reviewVideo.src = url;
    reviewVideo.addEventListener("loadedmetadata", seekAndPlay, { once: true });
    reviewVideo.load();
  } else {
    seekAndPlay();
  }
}

function commitInspectorFields() {
  const clip = getSelectedClip();
  if (!clip) return;
  clip.title = $("rev-slug").value.trim() || clip.title;
  clip.cover = $("rev-cover").value.trim();
  clip.hook = $("rev-hook").value.trim();
  clip.post_title = $("rev-post-title").value.trim();
  clip.description = $("rev-description").value.trim();
  clip.hashtags = $("rev-hashtags").value
    .split(/[\s,;]+/)
    .map((t) => t.trim())
    .filter(Boolean)
    .map((t) => (t.startsWith("#") ? t : `#${t}`));
}

function updateWordCount(text) {
  const count = (text || "").trim().split(/\s+/).filter(Boolean).length;
  $("rev-word-count").textContent = `${count} words`;
}

function updateCaptionLength() {
  const combined = [$("rev-post-title").value.trim(), $("rev-description").value.trim(), $("rev-hashtags").value.trim()]
    .filter(Boolean)
    .join("\n");
  $("rev-caption-len").textContent = `${combined.length} / 2200`;
}

async function saveReviewChanges(andRender, ctx) {
  if (!bundle || !activeTarget) return;
  commitInspectorFields();
  try {
    const res = await api("/api/review/save", {
      method: "POST",
      body: {
        workspace: bundle.workspace,
        clips: bundle.clips,
        word_edits: wordEdits,
        stem_prefix: activeTarget.stem_prefix || "",
      },
    });
    wordEdits = {};
    toast(`Changes saved (${res.enabled_count} approved)`, "ok");

    if (andRender) {
      const payload = getPipelineFormPayload({
        step: "render",
        force: false,
        omit_urls: true,
        workspace_override: activeTarget.is_batch ? activeTarget.workspace : null,
        stem_prefix_override: activeTarget.stem_prefix || "",
      });
      await api("/api/runner/start", { method: "POST", body: payload });
      ctx.expandConsole();
      ctx.navigate("pipeline");
      toast("Rendering approved clips", "info");
    } else {
      await loadBundle(ctx);
    }
  } catch (err) {
    toast(err.message, "err");
  }
}

export function initReviewView(ctx) {
  reviewVideo = $("rev-video");

  reviewVideo.addEventListener("timeupdate", () => {
    const clip = getSelectedClip();
    if (!clip || $("rev-video-wrap").hidden) return;
    if (!reviewVideo.paused && reviewVideo.currentTime >= Number(clip._end_sec || 0)) {
      reviewVideo.pause();
      reviewVideo.currentTime = Number(clip._start_sec || 0);
    }
  });

  $("rev-workspace-select").addEventListener("change", (e) => {
    const ws = e.detail.value;
    activeTarget = targets.find((t) => t.workspace === ws) || targets[0] || null;
    loadBundle(ctx);
  });

  $("rev-goto-pipeline-btn").addEventListener("click", () => ctx.navigate("pipeline"));

  $("rev-play-segment-btn").addEventListener("click", () => {
    const clip = getSelectedClip();
    if (!clip) return;
    if (!$("rev-video-wrap").hidden && !reviewVideo.paused) {
      reviewVideo.pause();
      return;
    }
    loadSegmentPlayer(clip, true);
  });

  $("rev-ext-segment-btn").addEventListener("click", async () => {
    const clip = getSelectedClip();
    if (!clip || !bundle) return;
    try {
      await api("/api/review/preview-segment", {
        method: "POST",
        body: {
          workspace: bundle.workspace,
          start_sec: clip._start_sec,
          end_sec: clip._end_sec,
          title: clip.title || `Clip #${clip._index}`,
        },
      });
      toast("Opened segment in external player", "info");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // Timestamp Nudge Pills (-2s, -0.5s, +0.5s, +2s)
  document.querySelectorAll("[data-rev-nudge]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const clip = getSelectedClip();
      if (!clip || !bundle) return;
      commitInspectorFields();
      const [field, deltaStr] = btn.dataset.revNudge.split(":");
      try {
        const res = await api("/api/review/nudge", {
          method: "POST",
          body: { workspace: bundle.workspace, clip, field, delta: parseFloat(deltaStr) },
        });
        clip[field] = res.timestamp;
        clip._start_sec = res.start_sec;
        clip._end_sec = res.end_sec;
        clip._duration = res.duration;
        clip._transcript = res.transcript;

        $("rev-start-ts").value = clip.start;
        $("rev-end-ts").value = clip.end;
        $("rev-duration-badge").textContent = `${res.duration.toFixed(1)}s`;
        updateFilmstrip(clip);
        renderClipList(ctx);

        if (!wordEdits[String(clip._index)]) {
          $("rev-transcript").value = res.transcript;
          updateWordCount(res.transcript);
        }
      } catch (err) {
        toast(err.message, "err");
      }
    });
  });

  // Manual timestamp edits
  const onManualTsChange = async (field) => {
    const clip = getSelectedClip();
    if (!clip || !bundle) return;
    const val = $(field === "start" ? "rev-start-ts" : "rev-end-ts").value.trim();
    if (!val || val === clip[field]) return;
    clip[field] = val;
    try {
      const res = await api("/api/review/nudge", {
        method: "POST",
        body: { workspace: bundle.workspace, clip, field, delta: 0 },
      });
      clip[field] = res.timestamp;
      clip._start_sec = res.start_sec;
      clip._end_sec = res.end_sec;
      clip._duration = res.duration;
      clip._transcript = res.transcript;
      $("rev-duration-badge").textContent = `${res.duration.toFixed(1)}s`;
      updateFilmstrip(clip);
      renderClipList(ctx);
    } catch (err) {
      toast(err.message, "err");
    }
  };
  $("rev-start-ts").addEventListener("change", () => onManualTsChange("start"));
  $("rev-end-ts").addEventListener("change", () => onManualTsChange("end"));

  // Transcript & Metadata live tracking
  $("rev-transcript").addEventListener("input", () => {
    const clip = getSelectedClip();
    if (!clip) return;
    const txt = $("rev-transcript").value;
    wordEdits[String(clip._index)] = txt;
    updateWordCount(txt);
  });
  for (const id of ["rev-post-title", "rev-description", "rev-hashtags"]) {
    $(id).addEventListener("input", updateCaptionLength);
  }

  // Regenerate Social Copy from edited transcript
  $("rev-regen-copy-btn").addEventListener("click", async () => {
    const clip = getSelectedClip();
    if (!clip || !bundle) return;
    commitInspectorFields();
    try {
      toast("Regenerating social copy...", "info");
      const res = await api("/api/review/regenerate-social", {
        method: "POST",
        body: {
          workspace: bundle.workspace,
          clip,
          transcript_text: $("rev-transcript").value,
          sibling_clips: bundle.clips.filter((c) => c._index !== clip._index),
        },
      });
      Object.assign(clip, res.clip);
      selectClip(clip._index);
      toast("Social copy regenerated", "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // Global Find & Replace inline bar
  $("rev-find-toggle-btn").addEventListener("click", () => {
    const bar = $("rev-find-bar");
    bar.hidden = !bar.hidden;
    if (!bar.hidden) $("rev-find-input").focus();
  });
  $("rev-find-close-btn").addEventListener("click", () => {
    $("rev-find-bar").hidden = true;
  });
  $("rev-find-apply-btn").addEventListener("click", async () => {
    if (!bundle) return;
    const findText = $("rev-find-input").value;
    if (!findText) {
      toast("Enter a word or phrase to find", "err");
      return;
    }
    try {
      const res = await api("/api/review/global-replace", {
        method: "POST",
        body: {
          workspace: bundle.workspace,
          find_text: findText,
          replace_text: $("rev-replace-input").value,
          match_case: getSwitch("rev-find-case"),
          whole_word: getSwitch("rev-find-whole"),
        },
      });
      toast(`Replaced ${res.total} occurrence(s)`, "ok");
      await loadBundle(ctx);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("rev-revert-words-btn").addEventListener("click", async () => {
    if (!bundle) return;
    try {
      await api(`/api/review/revert-words?workspace=${encodeURIComponent(bundle.workspace)}`, { method: "POST" });
      toast("Reverted words.json backup", "ok");
      await loadBundle(ctx);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // Bulk Approve / Reject < Score / Delete Rejected
  $("rev-approve-all-btn").addEventListener("click", () => {
    if (!bundle?.clips) return;
    for (const c of bundle.clips) c.enabled = true;
    renderClipList(ctx);
    updateSummaryPill(ctx);
    toast("All clips approved", "ok");
  });

  $("rev-reject-below-btn").addEventListener("click", () => {
    if (!bundle?.clips) return;
    const threshold = Number(getStepper("rev-reject-score") || 6.0);
    let count = 0;
    for (const c of bundle.clips) {
      if (Number(c.score || 0) < threshold) {
        c.enabled = false;
        count++;
      }
    }
    renderClipList(ctx);
    updateSummaryPill(ctx);
    toast(`Skipped ${count} clip(s) below ${threshold.toFixed(1)}`, "info");
  });

  bindInlineConfirm($("rev-delete-rejected-btn"), "Confirm Delete?", () => {
    if (!bundle?.clips) return;
    const kept = bundle.clips.filter((c) => c.enabled !== false);
    const removed = bundle.clips.length - kept.length;
    if (!removed) {
      toast("No skipped clips to delete", "info");
      return;
    }
    kept.forEach((c, idx) => {
      c._index = idx + 1;
    });
    bundle.clips = kept;
    wordEdits = {};
    selectedIdx = kept[0]?._index ?? null;
    renderClipList(ctx);
    updateSummaryPill(ctx);
    selectClip(selectedIdx);
    toast(`Removed ${removed} skipped clip(s) — click Save Changes to persist`, "info");
  });

  $("rev-save-btn").addEventListener("click", () => saveReviewChanges(false, ctx));
  $("rev-save-render-btn").addEventListener("click", () => saveReviewChanges(true, ctx));
}
