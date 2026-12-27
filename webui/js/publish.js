// View 4: Publish — Multi-Platform Accounts & Background systemd Queue & Scheduler.

import {
  $,
  api,
  toast,
  formatBytes,
  intervalTokenFromMinutes,
  bindInlineConfirm,
  escapeHtml,
} from "./api.js?v=20261227";
import {
  setSelectOptions,
  getSelectValue,
  setSelectValue,
  hasSelectOption,
  getSwitch,
  setSwitch,
  getStepper,
  setStepper,
} from "./components.js?v=20261227";
import { getPipelineFormPayload, renderPipelinePlatformDots } from "./pipeline.js?v=20261227";
import { updateUiState } from "./ui_state.js?v=20261227";

let loadedBufferChannels = [];
let pubBufferToggleTouched = false;
let pubIntervalTouched = false;
const VALID_PUBLISH_TABS = new Set(["queue", "buffer", "tiktok", "youtube", "instagram"]);

function getSelectedPlatformsFromPublish() {
  const plats = [];
  if (getSwitch("pub-use-tiktok")) plats.push("tiktok");
  if (getSwitch("pub-use-youtube")) plats.push("youtube");
  if (getSwitch("pub-use-instagram")) plats.push("instagram");
  if (getSwitch("pub-use-buffer")) plats.push("buffer");
  return plats;
}

export function switchPublishSubtab(tab, { silent = false } = {}) {
  if (!VALID_PUBLISH_TABS.has(tab)) return;
  const subtabButtons = Array.from(document.querySelectorAll("#pub-subtabs .pill-opt[data-pub-tab]"));
  for (const btn of subtabButtons) {
    const name = btn.dataset.pubTab;
    btn.classList.toggle("is-active", name === tab);
    const pane = $(`pub-pane-${name}`);
    if (pane) pane.hidden = name !== tab;
  }
  if (!silent) {
    updateUiState({ publish_tab: tab });
  }
}

export function hydratePublishUiState(uiState = {}, { resetTouched = false } = {}) {
  if (resetTouched) {
    pubBufferToggleTouched = false;
    pubIntervalTouched = false;
  }
  if (!uiState || typeof uiState !== "object") return;
  if (typeof uiState.publish_tab === "string" && VALID_PUBLISH_TABS.has(uiState.publish_tab)) {
    switchPublishSubtab(uiState.publish_tab, { silent: true });
  }
  if (Array.isArray(uiState.publish_platforms)) {
    const set = new Set(uiState.publish_platforms);
    setSwitch("pub-use-tiktok", set.has("tiktok"), true);
    setSwitch("pub-use-youtube", set.has("youtube"), true);
    setSwitch("pub-use-instagram", set.has("instagram"), true);
    setSwitch("pub-use-buffer", set.has("buffer"), true);
    pubBufferToggleTouched = true;
  }
  if (typeof uiState.publish_interval === "string" && hasSelectOption("pub-interval", uiState.publish_interval)) {
    setSelectValue("pub-interval", uiState.publish_interval, true);
    pubIntervalTouched = true;
  }
  if ($("pub-only")) $("pub-only").value = "";
}

export function resetPublishUiControls(config = {}) {
  switchPublishSubtab("queue", { silent: true });
  pubBufferToggleTouched = false;
  pubIntervalTouched = false;
  setSwitch("pub-use-tiktok", true, true);
  setSwitch("pub-use-youtube", false, true);
  setSwitch("pub-use-instagram", false, true);
  setSwitch("pub-use-buffer", Boolean(config?.buffer?.enabled ?? false), true);
  setSelectValue("pub-interval", intervalTokenFromMinutes(config?.tiktok?.publish_interval_minutes ?? 180), true);
  if ($("pub-only")) $("pub-only").value = "";
}

const DEFAULT_BUFFER_MODES = [
  { value: "shareNow", label: "Share Now" },
  { value: "addToQueue", label: "Add to Queue" },
  { value: "customScheduled", label: "Custom Schedule" },
];

export function hydratePublishOptions(options = {}) {
  setSelectOptions("pub-interval", options.publish_intervals, "3h");
  setSelectOptions("acc-tt-mode", options.tiktok_modes, "direct");
  setSelectOptions("acc-tt-privacy", options.tiktok_privacy, "PUBLIC_TO_EVERYONE");
  setSelectOptions("acc-yt-privacy", options.youtube_privacy, "public");
  setSelectOptions("acc-yt-category", options.youtube_categories, "24");
  setSelectOptions("acc-ig-hosting", options.ig_hosting, "none");
  setSelectOptions("acc-buf-mode", options.buffer_modes || DEFAULT_BUFFER_MODES, "shareNow");
  setSelectOptions("acc-buf-channel", [{ value: "", label: "Click 'Test & Load Channels'..." }], "");
}

function setBufferFeedback(message, tone = "info") {
  const el = $("acc-buf-feedback");
  if (!el) return;
  const clean = String(message || "").trim();
  if (!clean) {
    el.hidden = true;
    el.textContent = "";
    el.className = "inline-feedback";
    return;
  }
  el.hidden = false;
  el.textContent = clean;
  el.className = `inline-feedback ${tone === "ok" ? "is-ok" : tone === "err" ? "is-err" : "is-info"}`;
}

export async function refreshPublishView(ctx) {
  try {
    const data = await api("/api/publish/status");
    const platforms = { ...(data.platforms || {}) };
    if (!platforms.buffer && data.buffer) {
      platforms.buffer = {
        connected: Boolean(data.buffer.connected),
        label: data.buffer.channel_id
          ? `channel ${String(data.buffer.channel_id).slice(0, 14)}`
          : data.buffer.has_api_key
            ? "API key saved (no channel)"
            : "not configured",
        detail: `mode=${data.buffer.post_mode || "shareNow"}, enabled=${Boolean(data.buffer.enabled)}`,
      };
    }
    renderConnectionBadges(platforms);
    renderPipelinePlatformDots(platforms);
    renderSystemdAndBatch(data);
    renderQueueRows(data.queue || [], ctx);
    renderHistoryAndLog(data.history || [], data.scheduler_log || "");
    fillAccountForms(platforms, data.config || {}, data.buffer || null);

    const pending = (data.queue || []).filter((q) => ["pending", "uploading"].includes(q.status)).length;
    ctx?.setNavBadge("publish", pending);
  } catch (err) {
    toast(err.message, "err");
  }
}

function renderConnectionBadges(platforms) {
  const host = $("pub-conn-badges");
  if (!host || !platforms) return;
  host.innerHTML = "";
  const names = { tiktok: "TikTok", youtube: "YouTube", instagram: "Instagram", buffer: "Buffer" };
  for (const key of ["tiktok", "youtube", "instagram", "buffer"]) {
    const p = platforms[key] || {};
    const pill = document.createElement("span");
    pill.className = `pill-badge ${p.connected ? "tone-sage" : ""}`;
    pill.title = p.detail || p.label || "";
    pill.innerHTML = `<span class="status-dot ${p.connected ? "is-ok" : ""}"></span>${names[key]}`;
    host.appendChild(pill);
  }
}

function renderSystemdAndBatch(data) {
  const sd = data.systemd || {};
  const badge = $("pub-systemd-badge");
  const btn = $("pub-systemd-btn");
  if (sd.active) {
    badge.className = "pill-badge tone-sage";
    badge.textContent = "Active (1m timer)";
    btn.textContent = "Uninstall Timer";
    btn.dataset.installed = "1";
  } else if (sd.installed) {
    badge.className = "pill-badge tone-amber";
    badge.textContent = "Installed (inactive)";
    btn.textContent = "Uninstall Timer";
    btn.dataset.installed = "1";
  } else {
    badge.className = "pill-badge";
    badge.textContent = "Not installed";
    btn.textContent = "Install Timer";
    btn.dataset.installed = "0";
  }

  const bc = data.batch_cache || { count: 0, bytes: 0 };
  $("pub-batch-size-badge").textContent = `${bc.count} slots (${formatBytes(bc.bytes)})`;
  setSwitch("pub-auto-clean-switch", Boolean(data.config?.maintenance?.auto_clean_batch_cache));
}

function renderQueueRows(rows, ctx) {
  const tbody = $("pub-queue-tbody");
  tbody.innerHTML = "";
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="5" class="empty-box" style="padding: 20px;">Queue is empty. Render clips and click Publish / Enqueue above.</td></tr>`;
    return;
  }

  for (const item of rows) {
    const tr = document.createElement("tr");
    const status = item.status || "pending";
    const upperSt = String(status).toUpperCase();
    const isDone =
      ["published", "completed"].includes(status) ||
      ["PUBLISH_COMPLETE", "PUBLISHED_YOUTUBE", "SCHEDULED_YOUTUBE", "PUBLISHED_INSTAGRAM", "PUBLISHED_BUFFER", "SCHEDULED_BUFFER"].includes(upperSt);
    const tone = isDone
      ? "tone-sage"
      : status === "failed"
        ? "tone-rose"
        : status === "uploading"
          ? "tone-coral"
          : "tone-amber";

    const id = item.id || item.item_id || "";
    const src = item._source || "tiktok";
    const sched = item.scheduled_at_local || item.scheduled_at || item.scheduled_iso || "-";
    const clipName = item.stem || item.filename || item.file || item.title || id;

    tr.innerHTML = `
      <td><strong>${escapeHtml(item.platform || "tiktok")}</strong></td>
      <td class="mono">${escapeHtml(clipName)}</td>
      <td class="mono muted-text">${escapeHtml(sched)}</td>
      <td><span class="pill-badge ${tone}">${escapeHtml(status)}</span></td>
      <td style="text-align: right;"><div class="card-actions" style="justify-content: flex-end;"></div></td>
    `;

    const actions = tr.querySelector(".card-actions");
    if (status === "pending") {
      const pubNow = document.createElement("button");
      pubNow.type = "button";
      pubNow.className = "btn btn-secondary btn-xs";
      pubNow.textContent = "Publish Now";
      pubNow.addEventListener("click", () => runQueueAction({ action: "publish_now", source: src, item_id: id }, ctx));
      actions.appendChild(pubNow);

      if (src === "tiktok") {
        const whenInp = document.createElement("input");
        whenInp.type = "text";
        whenInp.className = "mono";
        whenInp.placeholder = "+1h";
        whenInp.style.width = "68px";
        whenInp.style.height = "25px";
        whenInp.style.fontSize = "11.5px";
        whenInp.style.padding = "0 6px";
        whenInp.title = "Reschedule (+30m, +2h, 18:30, now)";

        const reschedBtn = document.createElement("button");
        reschedBtn.type = "button";
        reschedBtn.className = "btn btn-ghost btn-xs";
        reschedBtn.textContent = "Reschedule";
        reschedBtn.addEventListener("click", () =>
          runQueueAction(
            { action: "reschedule", source: src, item_id: id, when_spec: whenInp.value.trim() || "+1h" },
            ctx
          )
        );
        actions.appendChild(whenInp);
        actions.appendChild(reschedBtn);
      }
    }

    if (status === "failed" || status === "cancelled") {
      const retryBtn = document.createElement("button");
      retryBtn.type = "button";
      retryBtn.className = "btn btn-secondary btn-xs";
      retryBtn.textContent = "Retry";
      retryBtn.addEventListener("click", () => runQueueAction({ action: "retry", source: src, item_id: id }, ctx));
      actions.appendChild(retryBtn);
    }

    const rmBtn = document.createElement("button");
    rmBtn.type = "button";
    rmBtn.className = "btn btn-danger-soft btn-xs";
    rmBtn.textContent = "Remove";
    bindInlineConfirm(rmBtn, "Confirm?", () => runQueueAction({ action: "remove", source: src, item_id: id }, ctx));
    actions.appendChild(rmBtn);

    tbody.appendChild(tr);
  }
}

async function runQueueAction(body, ctx) {
  try {
    const res = await api("/api/publish/queue/action", { method: "POST", body });
    if (body.action === "publish_now" || body.action === "run_tick") {
      ctx?.expandConsole();
    }
    toast(res.message || "Queue updated", "ok");
    await refreshPublishView(ctx);
  } catch (err) {
    toast(err.message, "err");
  }
}

function renderHistoryAndLog(history, logTail) {
  const tbody = $("pub-history-tbody");
  tbody.innerHTML = "";
  if (!history.length) {
    tbody.innerHTML = `<tr><td colspan="3" class="empty-box" style="padding: 16px;">No published clips recorded yet.</td></tr>`;
  } else {
    for (const row of history.slice(0, 30)) {
      const tr = document.createElement("tr");
      const clipName = row.stem || row.filename || row.file || row.key || "-";
      const at = row.published_at || row.uploaded_at || "-";
      tr.innerHTML = `
        <td>${escapeHtml(row.platform || "tiktok")}</td>
        <td class="mono">${escapeHtml(clipName)}</td>
        <td class="mono muted-text">${escapeHtml(at)}</td>
      `;
      tbody.appendChild(tr);
    }
  }
  $("pub-scheduler-log").textContent = logTail || "No scheduler activity logged yet.";
}

function fillAccountForms(platforms, config = {}, bufferStatus = null) {
  const tt = config?.tiktok || {};
  const yt = config?.youtube || {};
  const ig = config?.instagram || {};
  const buf = { ...(config?.buffer || {}), ...(bufferStatus || {}) };

  // Buffer (Public TikTok)
  const bufConnected = Boolean(platforms?.buffer?.connected ?? buf.connected);
  const bufStatusEl = $("acc-buf-status");
  if (bufStatusEl) {
    bufStatusEl.textContent = bufConnected
      ? `Ready: ${platforms?.buffer?.label || `channel ${buf.channel_id}`}${platforms?.buffer?.detail ? ` (${platforms.buffer.detail})` : ""}`
      : platforms?.buffer?.label || (buf.has_api_key ? "API key saved — load & select a channel" : "Not configured");
  }
  const bufHintEl = $("acc-buf-key-hint");
  if (bufHintEl) {
    bufHintEl.textContent = buf.has_api_key
      ? `(${buf.api_key_hint || "stored"}${buf.key_source === "env" ? ", env" : ""})`
      : "(not set)";
  }
  if ($("acc-buf-api-key")) $("acc-buf-api-key").value = "";
  if ($("acc-buf-org-id")) $("acc-buf-org-id").value = buf.organization_id || "";
  if ($("acc-buf-channel-id")) $("acc-buf-channel-id").value = buf.channel_id || "";
  setSelectValue("acc-buf-mode", buf.post_mode || "shareNow");
  setSwitch("acc-buf-enabled", Boolean(buf.enabled));
  setSwitch("acc-buf-hashtags", Boolean(buf.include_hashtags ?? true));
  if (!pubBufferToggleTouched) {
    setSwitch("pub-use-buffer", Boolean(buf.enabled));
  }
  if (loadedBufferChannels.length) {
    const targetId = buf.channel_id || getSelectValue("acc-buf-channel");
    if (targetId && loadedBufferChannels.some((c) => c.id === targetId)) {
      setSelectValue("acc-buf-channel", targetId);
    }
  } else if (buf.channel_id) {
    setSelectOptions(
      "acc-buf-channel",
      [{ value: buf.channel_id, label: `Saved channel (${buf.channel_id})` }],
      buf.channel_id
    );
  } else {
    setSelectOptions("acc-buf-channel", [{ value: "", label: "Click 'Test & Load Channels'..." }], "");
  }

  // TikTok
  $("acc-tt-status").textContent = platforms?.tiktok?.connected
    ? `Connected: ${platforms.tiktok.label}${platforms.tiktok.detail ? ` (${platforms.tiktok.detail})` : ""}`
    : platforms?.tiktok?.detail || "Not connected";
  $("acc-tt-key-hint").textContent = tt.has_client_key ? `(${tt.client_key_hint})` : "(not set)";
  $("acc-tt-secret-hint").textContent = tt.has_client_secret ? `(${tt.client_secret_hint})` : "(not set)";
  $("acc-tt-client-key").value = "";
  $("acc-tt-client-secret").value = "";
  $("acc-tt-redirect").value = tt.redirect_uri || "http://127.0.0.1:8765/callback/";
  setSelectValue("acc-tt-mode", tt.post_mode || "direct");
  setSelectValue("acc-tt-privacy", tt.privacy_level || "PUBLIC_TO_EVERYONE");
  $("acc-tt-tags").value = (tt.default_hashtags || []).join(" ");
  setSwitch("acc-tt-fallback", Boolean(tt.auto_fallback_self_only));
  setSwitch("acc-tt-censor", Boolean(tt.censor_profanity_in_caption));
  setSwitch("acc-tt-autopost", Boolean(tt.auto_post_after_render));
  if (!pubIntervalTouched) {
    setSelectValue("pub-interval", intervalTokenFromMinutes(tt.publish_interval_minutes ?? 180));
  }

  // YouTube
  $("acc-yt-status").textContent = platforms?.youtube?.connected
    ? `Connected: ${platforms.youtube.label}`
    : platforms?.youtube?.detail || "Not connected";
  $("acc-yt-client-id").value = yt.client_id || "";
  $("acc-yt-secret-hint").textContent = yt.has_client_secret ? `(${yt.client_secret_hint})` : "(not set)";
  $("acc-yt-client-secret").value = "";
  $("acc-yt-redirect").value = yt.redirect_uri || "http://127.0.0.1:8766/callback/";
  setSelectValue("acc-yt-privacy", yt.privacy_status || "public");
  setSelectValue("acc-yt-category", String(yt.category_id || "24"));
  setStepper("acc-yt-interval", yt.publish_interval_minutes ?? 180);
  setSwitch("acc-yt-kids", Boolean(yt.made_for_kids));
  setSwitch("acc-yt-shorts-tag", Boolean(yt.append_shorts_tag));
  setSwitch("acc-yt-native-sched", Boolean(yt.use_native_schedule));

  // Instagram
  $("acc-ig-status").textContent = platforms?.instagram?.connected
    ? `Configured: ${platforms.instagram.label}`
    : platforms?.instagram?.detail || "Not configured";
  $("acc-ig-user-id").value = ig.ig_user_id || "";
  $("acc-ig-token-hint").textContent = ig.has_access_token ? "(stored)" : "(not set)";
  $("acc-ig-token").value = "";
  $("acc-ig-api-ver").value = ig.api_version || "v22.0";
  $("acc-ig-app-id").value = ig.app_id || "";
  $("acc-ig-app-secret-hint").textContent = ig.has_app_secret ? "(stored)" : "(not set)";
  $("acc-ig-app-secret").value = "";
  setSelectValue("acc-ig-hosting", ig.hosting_mode || "none");
  $("acc-ig-s3-endpoint").value = ig.s3_endpoint || "";
  $("acc-ig-s3-region").value = ig.s3_region || "auto";
  $("acc-ig-s3-bucket").value = ig.s3_bucket || "";
  $("acc-ig-s3-key-hint").textContent = ig.has_s3_access_key_id ? "(stored)" : "(not set)";
  $("acc-ig-s3-key").value = "";
  $("acc-ig-s3-secret-hint").textContent = ig.has_s3_secret_access_key ? "(stored)" : "(not set)";
  $("acc-ig-s3-secret").value = "";
  $("acc-ig-public-url").value = ig.public_base_url || "";
  setStepper("acc-ig-interval", ig.publish_interval_minutes ?? 180);
  setSwitch("acc-ig-share-feed", Boolean(ig.share_to_feed));
  setSwitch("acc-ig-cleanup", Boolean(ig.cleanup_after_publish));
  syncIgHostingBridge();
}

function syncIgHostingBridge() {
  const mode = getSelectValue("acc-ig-hosting");
  const box = $("acc-ig-s3-box");
  box.hidden = mode === "none";
  const showS3 = mode === "s3_r2";
  for (const id of ["acc-ig-s3-ep-wrap", "acc-ig-s3-reg-wrap", "acc-ig-s3-bkt-wrap", "acc-ig-s3-key-wrap", "acc-ig-s3-sec-wrap"]) {
    $(id).hidden = !showS3;
  }
}

export function initPublishView(ctx) {
  // Pill sub-tabs (data-driven across all #pub-subtabs buttons -> #pub-pane-<tab>)
  const subtabButtons = Array.from(document.querySelectorAll("#pub-subtabs .pill-opt[data-pub-tab]"));
  for (const btn of subtabButtons) {
    btn.addEventListener("click", () => switchPublishSubtab(btn.dataset.pubTab));
  }

  for (const id of ["pub-use-tiktok", "pub-use-youtube", "pub-use-instagram", "pub-use-buffer"]) {
    $(id).addEventListener("change", () => {
      if (id === "pub-use-buffer") pubBufferToggleTouched = true;
      updateUiState({ publish_platforms: getSelectedPlatformsFromPublish() });
    });
  }

  $("pub-interval").addEventListener("change", (e) => {
    pubIntervalTouched = true;
    updateUiState({ publish_interval: e.detail.value });
  });

  $("pub-refresh-btn").addEventListener("click", () => refreshPublishView(ctx));

  const startMultiPublish = async (dryRun) => {
    const platforms = [];
    if (getSwitch("pub-use-tiktok")) platforms.push("tiktok");
    if (getSwitch("pub-use-youtube")) platforms.push("youtube");
    if (getSwitch("pub-use-instagram")) platforms.push("instagram");
    if (getSwitch("pub-use-buffer")) platforms.push("buffer");
    if (!platforms.length) {
      toast("Enable at least one platform", "err");
      return;
    }
    try {
      const payload = getPipelineFormPayload({
        step: "publish",
        platforms,
        publish_every: getSelectValue("pub-interval") || "3h",
        only: $("pub-only").value.trim(),
        dry_run: dryRun,
        omit_urls: true,
      });
      await api("/api/runner/start", { method: "POST", body: payload });
      ctx.expandConsole();
      toast(dryRun ? "Dry-run preview started" : "Publish job started", "info");
    } catch (err) {
      toast(err.message, "err");
    }
  };
  $("pub-dryrun-btn").addEventListener("click", () => startMultiPublish(true));
  $("pub-launch-btn").addEventListener("click", () => startMultiPublish(false));

  $("pub-systemd-btn").addEventListener("click", async () => {
    const installed = $("pub-systemd-btn").dataset.installed === "1";
    try {
      const res = await api(`/api/publish/systemd?enable=${!installed}`, { method: "POST" });
      toast(res.message, "ok");
      await refreshPublishView(ctx);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("pub-tick-now-btn").addEventListener("click", () => runQueueAction({ action: "run_tick" }, ctx));
  $("pub-clear-failed-btn").addEventListener("click", () => runQueueAction({ action: "clear_failed" }, ctx));

  $("pub-auto-clean-switch").addEventListener("change", async (e) => {
    try {
      await api("/api/publish/maintenance", {
        method: "POST",
        body: { auto_clean_batch_cache: Boolean(e.detail.value) },
      });
      toast("Auto-clean preference saved", "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  bindInlineConfirm($("pub-clean-batch-btn"), "Confirm Clean?", async () => {
    try {
      const res = await api("/api/workspace/batch-cache/clean", { method: "POST" });
      toast(`Cleaned ${res.cleaned} batch slot(s) (${formatBytes(res.freed_bytes)})`, "ok");
      await refreshPublishView(ctx);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // Buffer (Public TikTok) account save / test & load channels / clear key
  const saveBuffer = async (overrides = {}) => {
    const typedKey = $("acc-buf-api-key").value.trim();
    const res = await api("/api/publish/config/buffer", {
      method: "POST",
      body: {
        api_key: typedKey || null,
        enabled: getSwitch("acc-buf-enabled"),
        organization_id: $("acc-buf-org-id").value.trim(),
        channel_id: $("acc-buf-channel-id").value.trim(),
        post_mode: getSelectValue("acc-buf-mode") || "shareNow",
        include_hashtags: getSwitch("acc-buf-hashtags"),
        ...overrides,
      },
    });
    setSwitch("pipe-plat-buffer", Boolean(res.config?.enabled));
    return res;
  };

  $("acc-buf-channel").addEventListener("change", (e) => {
    const chId = e.detail?.value || "";
    const ch = loadedBufferChannels.find((c) => c.id === chId);
    if (ch) {
      $("acc-buf-channel-id").value = ch.id;
      $("acc-buf-org-id").value = ch.organization_id || "";
    }
  });

  $("acc-buf-save-btn").addEventListener("click", async () => {
    try {
      const res = await saveBuffer();
      const cfg = res.config || {};
      const msg = cfg.has_api_key
        ? cfg.channel_id
          ? `Buffer settings saved (key ${cfg.api_key_hint || "stored"}, channel ${cfg.channel_id}, mode ${cfg.post_mode}).`
          : `Buffer API key saved (${cfg.api_key_hint || "stored"}). Click "Test & Load Channels" to select a channel.`
        : "Buffer settings saved (no API key stored yet).";
      setBufferFeedback(msg, "ok");
      toast("Buffer settings saved", "ok");
      await refreshPublishView(ctx);
    } catch (err) {
      setBufferFeedback(err.message, "err");
      toast(err.message, "err");
    }
  });

  $("acc-buf-test-btn").addEventListener("click", async () => {
    const btn = $("acc-buf-test-btn");
    const origLabel = btn.textContent;
    btn.disabled = true;
    btn.textContent = "Testing...";
    setBufferFeedback("Connecting to Buffer API and loading channels...", "info");
    try {
      const typedKey = $("acc-buf-api-key").value.trim();
      const res = await api("/api/publish/buffer/test", {
        method: "POST",
        body: typedKey ? { api_key: typedKey } : {},
      });
      if (!res.ok) {
        const errMsg = res.error || "Buffer connection failed.";
        setBufferFeedback(errMsg, "err");
        toast(errMsg, "err");
        return;
      }
      const channels = res.channels || [];
      loadedBufferChannels = channels;
      if (!channels.length) {
        setSelectOptions("acc-buf-channel", [{ value: "", label: "No connected channels found" }], "");
        setBufferFeedback(
          `Connected (${(res.organizations || []).length} organization(s)), but no Buffer channels are connected yet.`,
          "info"
        );
        toast("Connected to Buffer, no channels found", "info");
        if (typedKey) {
          await saveBuffer();
          await refreshPublishView(ctx);
        }
        return;
      }

      const opts = channels.map((ch) => {
        const tag = ch.is_tiktok ? "[TikTok] " : `[${ch.service || "channel"}] `;
        const title = ch.display_name || ch.name || ch.id;
        const flags = [];
        if (ch.organization_name) flags.push(ch.organization_name);
        if (ch.is_disconnected) flags.push("disconnected");
        if (ch.is_locked) flags.push("locked");
        return {
          value: ch.id,
          label: `${tag}${title}`,
          hint: flags.join(" • "),
        };
      });

      const currentId = $("acc-buf-channel-id").value.trim();
      const tiktokChannels = channels.filter((c) => c.is_tiktok);
      let picked = channels.find((c) => c.id === currentId) || null;
      if (!picked) {
        if (tiktokChannels.length === 1) {
          picked = tiktokChannels[0];
        } else if (tiktokChannels.length > 1) {
          picked = tiktokChannels.find((c) => !c.is_disconnected) || tiktokChannels[0];
        } else {
          picked = channels[0];
        }
      }

      setSelectOptions("acc-buf-channel", opts, picked ? picked.id : "");
      if (picked) {
        $("acc-buf-channel-id").value = picked.id;
        $("acc-buf-org-id").value = picked.organization_id || "";
      }

      await saveBuffer({
        organization_id: picked ? picked.organization_id || "" : $("acc-buf-org-id").value.trim(),
        channel_id: picked ? picked.id : $("acc-buf-channel-id").value.trim(),
      });

      const ttCount = tiktokChannels.length;
      setBufferFeedback(
        `Loaded ${channels.length} channel(s) (${ttCount} TikTok).${picked ? ` Selected ${picked.display_name || picked.name || picked.id} and saved org/channel IDs.` : ""}`,
        "ok"
      );
      toast(
        picked
          ? `Buffer connected — selected ${picked.is_tiktok ? "TikTok " : ""}${picked.display_name || picked.name || picked.id}`
          : `Buffer connected — loaded ${channels.length} channel(s)`,
        "ok"
      );
      await refreshPublishView(ctx);
    } catch (err) {
      setBufferFeedback(err.message, "err");
      toast(err.message, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = origLabel;
    }
  });

  bindInlineConfirm($("acc-buf-disconnect-btn"), "Confirm Clear?", async () => {
    try {
      await api("/api/publish/disconnect/buffer", { method: "POST" });
      loadedBufferChannels = [];
      setBufferFeedback("Stored Buffer API key cleared from workspace/buffer_auth.json.", "info");
      toast("Buffer API key cleared", "info");
      await refreshPublishView(ctx);
    } catch (err) {
      setBufferFeedback(err.message, "err");
      toast(err.message, "err");
    }
  });

  // TikTok account save/connect/verify/disconnect
  const saveTikTok = async () => {
    const res = await api("/api/publish/config/tiktok", {
      method: "POST",
      body: {
        client_key: $("acc-tt-client-key").value.trim() || null,
        client_secret: $("acc-tt-client-secret").value.trim() || null,
        redirect_uri: $("acc-tt-redirect").value.trim(),
        post_mode: getSelectValue("acc-tt-mode"),
        privacy_level: getSelectValue("acc-tt-privacy"),
        default_hashtags: $("acc-tt-tags").value,
        auto_fallback_self_only: getSwitch("acc-tt-fallback"),
        censor_profanity_in_caption: getSwitch("acc-tt-censor"),
        auto_post_after_render: getSwitch("acc-tt-autopost"),
      },
    });
    setSwitch("pipe-auto-post", Boolean(res.config?.auto_post_after_render));
    toast("TikTok settings saved", "ok");
    await refreshPublishView(ctx);
  };
  $("acc-tt-save-btn").addEventListener("click", () => saveTikTok().catch((e) => toast(e.message, "err")));
  $("acc-tt-connect-btn").addEventListener("click", async () => {
    try {
      await saveTikTok();
      await api("/api/publish/connect/tiktok", { method: "POST" });
      ctx.expandConsole();
      toast("TikTok browser authorization started", "info");
    } catch (err) {
      toast(err.message, "err");
    }
  });
  $("acc-tt-verify-btn").addEventListener("click", async () => {
    try {
      const res = await api("/api/publish/verify/tiktok", { method: "POST" });
      toast(res.message, res.ok ? "ok" : "err");
      await refreshPublishView(ctx);
    } catch (err) {
      toast(err.message, "err");
    }
  });
  bindInlineConfirm($("acc-tt-disconnect-btn"), "Confirm Disconnect?", async () => {
    try {
      await api("/api/publish/disconnect/tiktok", { method: "POST" });
      toast("TikTok account disconnected", "info");
      await refreshPublishView(ctx);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // YouTube account save/connect/verify/disconnect
  const saveYouTube = async () => {
    await api("/api/publish/config/youtube", {
      method: "POST",
      body: {
        client_id: $("acc-yt-client-id").value.trim(),
        client_secret: $("acc-yt-client-secret").value.trim() || null,
        redirect_uri: $("acc-yt-redirect").value.trim(),
        privacy_status: getSelectValue("acc-yt-privacy"),
        category_id: getSelectValue("acc-yt-category"),
        publish_interval_minutes: Math.round(getStepper("acc-yt-interval") || 180),
        made_for_kids: getSwitch("acc-yt-kids"),
        append_shorts_tag: getSwitch("acc-yt-shorts-tag"),
        use_native_schedule: getSwitch("acc-yt-native-sched"),
      },
    });
    toast("YouTube settings saved", "ok");
    await refreshPublishView(ctx);
  };
  $("acc-yt-save-btn").addEventListener("click", () => saveYouTube().catch((e) => toast(e.message, "err")));
  $("acc-yt-copy-uri").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText($("acc-yt-redirect").value.trim());
      toast("Redirect URI copied", "ok");
    } catch {
      toast("Could not access clipboard", "err");
    }
  });
  $("acc-yt-connect-btn").addEventListener("click", async () => {
    try {
      await saveYouTube();
      await api("/api/publish/connect/youtube", { method: "POST" });
      ctx.expandConsole();
      toast("YouTube browser authorization started", "info");
    } catch (err) {
      toast(err.message, "err");
    }
  });
  $("acc-yt-verify-btn").addEventListener("click", async () => {
    try {
      const res = await api("/api/publish/verify/youtube", { method: "POST" });
      toast(res.message, res.ok ? "ok" : "err");
      await refreshPublishView(ctx);
    } catch (err) {
      toast(err.message, "err");
    }
  });
  bindInlineConfirm($("acc-yt-disconnect-btn"), "Confirm Disconnect?", async () => {
    try {
      await api("/api/publish/disconnect/youtube", { method: "POST" });
      toast("YouTube channel disconnected", "info");
      await refreshPublishView(ctx);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // Instagram account save/verify/exchange/disconnect
  $("acc-ig-hosting").addEventListener("change", syncIgHostingBridge);
  const saveInstagram = async () => {
    await api("/api/publish/config/instagram", {
      method: "POST",
      body: {
        api_version: $("acc-ig-api-ver").value.trim(),
        share_to_feed: getSwitch("acc-ig-share-feed"),
        hosting_mode: getSelectValue("acc-ig-hosting"),
        s3_endpoint: $("acc-ig-s3-endpoint").value.trim(),
        s3_region: $("acc-ig-s3-region").value.trim(),
        s3_bucket: $("acc-ig-s3-bucket").value.trim(),
        public_base_url: $("acc-ig-public-url").value.trim(),
        cleanup_after_publish: getSwitch("acc-ig-cleanup"),
        publish_interval_minutes: Math.round(getStepper("acc-ig-interval") || 180),
        ig_user_id: $("acc-ig-user-id").value.trim(),
        app_id: $("acc-ig-app-id").value.trim(),
        access_token: $("acc-ig-token").value.trim() || null,
        app_secret: $("acc-ig-app-secret").value.trim() || null,
        s3_access_key_id: $("acc-ig-s3-key").value.trim() || null,
        s3_secret_access_key: $("acc-ig-s3-secret").value.trim() || null,
      },
    });
    toast("Instagram settings saved", "ok");
    await refreshPublishView(ctx);
  };
  $("acc-ig-save-btn").addEventListener("click", () => saveInstagram().catch((e) => toast(e.message, "err")));
  $("acc-ig-verify-btn").addEventListener("click", async () => {
    try {
      await saveInstagram();
      const res = await api("/api/publish/verify/instagram", { method: "POST" });
      toast(res.message, res.ok ? "ok" : "err");
      await refreshPublishView(ctx);
    } catch (err) {
      toast(err.message, "err");
    }
  });
  $("acc-ig-exchange-btn").addEventListener("click", async () => {
    try {
      await saveInstagram();
      const res = await api("/api/publish/instagram/exchange-token", { method: "POST" });
      toast(res.message, "ok");
      await refreshPublishView(ctx);
    } catch (err) {
      toast(err.message, "err");
    }
  });
  bindInlineConfirm($("acc-ig-disconnect-btn"), "Confirm Disconnect?", async () => {
    try {
      await api("/api/publish/disconnect/instagram", { method: "POST" });
      toast("Instagram credentials removed", "info");
      await refreshPublishView(ctx);
    } catch (err) {
      toast(err.message, "err");
    }
  });
}
