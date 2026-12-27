"""Unified multi-platform publishing orchestrator for TikTok, YouTube Shorts, and Instagram Reels.

Design:
  - TikTok delegates directly to the untouched `tiktok.py` and `workspace/tiktok_queue.json`.
  - YouTube Shorts and Instagram Reels share a dedicated, file-locked `workspace/publish_queue.json`
    with independent per-platform deduplication history, native YouTube `publishAt` scheduling,
    and background tick support for `scheduler.py`.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
import secrets
import time
from typing import Iterator

import buffer_pub
import instagram_pub
import tiktok
import youtube_pub

PROJECT_ROOT = Path(__file__).resolve().parent
PLATFORMS = ("tiktok", "youtube", "instagram", "buffer")
NON_TIKTOK_PLATFORMS = ("youtube", "instagram", "buffer")

MULTI_QUEUE_FILENAME = "publish_queue.json"
MULTI_QUEUE_LOCK_FILENAME = ".publish_queue.lock"
TERMINAL_PUBLISHED_STATUSES = (
    "PUBLISHED_YOUTUBE",
    "SCHEDULED_YOUTUBE",
    "PUBLISHED_INSTAGRAM",
    "PUBLISHED_BUFFER",
    "SCHEDULED_BUFFER",
)
ACTIVE_QUEUE_STATUSES = ("pending", "uploading")

_PLATFORM_ALIASES = {
    "tt": "tiktok",
    "tiktok": "tiktok",
    "yt": "youtube",
    "youtube": "youtube",
    "shorts": "youtube",
    "youtube_shorts": "youtube",
    "ig": "instagram",
    "insta": "instagram",
    "instagram": "instagram",
    "reels": "instagram",
    "instagram_reels": "instagram",
    "buf": "buffer",
    "buffer": "buffer",
    "buffer_tiktok": "buffer",
}

_TRANSIENT_TOKENS = (
    "timeout",
    "timed out",
    "connection",
    "temporarily",
    "rate limit",
    "too many requests",
    "http 429",
    "http 500",
    "http 502",
    "http 503",
    "http 504",
)


# ----------------------------------------------------------------------------- platform parsing & formatting
def parse_platforms(raw: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """Parse 'tiktok,youtube,instagram' / 'all' / ['yt', 'ig'] -> deduplicated canonical platform list."""
    if raw is None:
        return []
    tokens: list[str] = []
    if isinstance(raw, str):
        tokens = [t.strip().lower() for t in raw.replace(";", ",").split(",") if t.strip()]
    else:
        for item in raw:
            tokens.extend(t.strip().lower() for t in str(item).replace(";", ",").split(",") if t.strip())

    out: list[str] = []
    for tok in tokens:
        if tok == "all":
            for p in PLATFORMS:
                if p not in out:
                    out.append(p)
            continue
        canon = _PLATFORM_ALIASES.get(tok)
        if not canon:
            raise ValueError(
                f"Unknown publish platform {tok!r} (supported: {', '.join(PLATFORMS)}, or 'all')"
            )
        if canon not in out:
            out.append(canon)
    return out


def format_platform_preview(platform: str, item: tiktok.PostItem, cfg: dict) -> dict:
    """Build platform-specific formatted metadata preview for dry-run output and GUI display."""
    if platform == "youtube":
        ycfg = youtube_pub.youtube_cfg(cfg)
        title, desc, tags = youtube_pub.format_shorts_metadata(item, ycfg)
        return {
            "platform": "youtube",
            "title": title,
            "description": desc,
            "tags": tags,
            "privacy": str(ycfg.get("privacy_status") or "public"),
            "native_schedule": bool(ycfg.get("use_native_schedule", True)),
        }
    if platform == "instagram":
        icfg = instagram_pub.instagram_cfg(cfg)
        caption = instagram_pub.format_reels_caption(item)
        return {
            "platform": "instagram",
            "title": item.post_title or item.stem,
            "caption": caption,
            "share_to_feed": bool(icfg.get("share_to_feed", True)),
            "hosting_mode": str(icfg.get("hosting_mode") or "none"),
        }
    if platform == "buffer":
        bcfg = buffer_pub.buffer_cfg(cfg)
        caption = buffer_pub.format_buffer_caption(item, cfg)
        return {
            "platform": "buffer",
            "title": item.post_title or item.stem,
            "caption": caption,
            "post_mode": str(bcfg.get("post_mode") or "shareNow"),
            "channel_id": str(bcfg.get("channel_id") or ""),
            "organization_id": str(bcfg.get("organization_id") or ""),
        }
    tcfg = cfg.get("tiktok", {})
    return {
        "platform": "tiktok",
        "title": item.post_title or item.stem,
        "caption": item.caption,
        "post_mode": str(tcfg.get("post_mode") or "direct"),
        "privacy": str(tcfg.get("privacy_level") or "PUBLIC_TO_EVERYONE"),
    }


# ----------------------------------------------------------------------------- workspace & queue persistence
def _resolve_root_ws(workspace: Path) -> Path:
    ws = Path(workspace).expanduser()
    ws = ws if ws.is_absolute() else (PROJECT_ROOT / ws)
    if ws.parent.name == "batch" and ws.parent.parent.exists():
        return ws.parent.parent
    return ws


def queue_path(workspace: Path) -> Path:
    return _resolve_root_ws(workspace) / MULTI_QUEUE_FILENAME


def queue_lock_path(workspace: Path) -> Path:
    return _resolve_root_ws(workspace) / MULTI_QUEUE_LOCK_FILENAME


@contextmanager
def _queue_lock(workspace: Path) -> Iterator[None]:
    lp = queue_lock_path(workspace)
    lp.parent.mkdir(parents=True, exist_ok=True)
    with lp.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _empty_queue() -> dict:
    return {
        "history": {p: {} for p in NON_TIKTOK_PLATFORMS},
        "schedule": [],
        "last_uploaded_epoch": {p: 0.0 for p in NON_TIKTOK_PLATFORMS},
    }


def _load_queue_unlocked(workspace: Path) -> dict:
    qp = queue_path(workspace)
    data = _empty_queue()
    if qp.is_file():
        try:
            raw = json.loads(qp.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if isinstance(raw.get("history"), dict):
                    for p in NON_TIKTOK_PLATFORMS:
                        if isinstance(raw["history"].get(p), dict):
                            data["history"][p] = dict(raw["history"][p])
                if isinstance(raw.get("schedule"), list):
                    data["schedule"] = [dict(e) for e in raw["schedule"] if isinstance(e, dict)]
                if isinstance(raw.get("last_uploaded_epoch"), dict):
                    for p in NON_TIKTOK_PLATFORMS:
                        try:
                            data["last_uploaded_epoch"][p] = float(raw["last_uploaded_epoch"].get(p) or 0.0)
                        except (TypeError, ValueError):
                            pass
        except (OSError, ValueError):
            pass
    return data


def _save_queue_unlocked(workspace: Path, data: dict) -> None:
    qp = queue_path(workspace)
    qp.parent.mkdir(parents=True, exist_ok=True)
    tmp = qp.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(qp)


def get_multi_queue_snapshot(workspace: Path) -> dict:
    with _queue_lock(workspace):
        return _load_queue_unlocked(workspace)


def mutate_multi_queue(workspace: Path, fn) -> dict:
    with _queue_lock(workspace):
        data = _load_queue_unlocked(workspace)
        fn(data)
        _save_queue_unlocked(workspace, data)
        return data


def clear_failed_entries(workspace: Path) -> int:
    removed = 0

    def _op(qd: dict) -> None:
        nonlocal removed
        before = len(qd["schedule"])
        qd["schedule"] = [e for e in qd["schedule"] if str(e.get("status") or "") not in ("failed", "cancelled")]
        removed = before - len(qd["schedule"])

    mutate_multi_queue(workspace, _op)
    return removed


def remove_queue_entry(workspace: Path, entry_id: str) -> bool:
    found = False

    def _op(qd: dict) -> None:
        nonlocal found
        before = len(qd["schedule"])
        qd["schedule"] = [e for e in qd["schedule"] if str(e.get("id") or "") != entry_id]
        found = len(qd["schedule"]) < before

    mutate_multi_queue(workspace, _op)
    return found


def retry_queue_entry(workspace: Path, entry_id: str) -> bool:
    updated = False

    def _op(qd: dict) -> None:
        nonlocal updated
        now = time.time()
        for e in qd["schedule"]:
            if str(e.get("id") or "") == entry_id:
                e["status"] = "pending"
                e["last_error"] = ""
                e["next_retry_epoch"] = 0.0
                e["scheduled_epoch"] = round(now, 2)
                e["scheduled_at"] = datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S")
                updated = True
                break

    mutate_multi_queue(workspace, _op)
    return updated


def _is_transient_error(msg: str) -> bool:
    low = str(msg or "").lower()
    return any(tok in low for tok in _TRANSIENT_TOKENS)


def _platform_default_interval(platform: str, cfg: dict) -> float:
    if platform == "youtube":
        return float(youtube_pub.youtube_cfg(cfg).get("publish_interval_minutes", 180))
    if platform == "instagram":
        return float(instagram_pub.instagram_cfg(cfg).get("publish_interval_minutes", 180))
    if platform == "buffer":
        bcfg = buffer_pub.buffer_cfg(cfg)
        if "publish_interval_minutes" in bcfg:
            return float(bcfg["publish_interval_minutes"])
        return float(cfg.get("tiktok", {}).get("publish_interval_minutes", 180))
    return float(cfg.get("tiktok", {}).get("publish_interval_minutes", 180))


def _new_entry_id(platform: str) -> str:
    prefix = {"youtube": "yt", "instagram": "ig", "buffer": "buf"}.get(platform, "mp")
    return f"{prefix}_{int(time.time())}_{secrets.token_hex(3)}"


def _build_entry(
    platform: str,
    item: tiktok.PostItem,
    scheduled_epoch: float,
    status: str = "pending",
    *,
    post_mode: str = "",
) -> dict:
    entry = {
        "id": _new_entry_id(platform),
        "platform": platform,
        "file": item.mp4_path.name,
        "mp4_path": str(item.mp4_path.resolve()),
        "signature": tiktok._clip_signature(item.mp4_path),
        "status": status,
        "scheduled_epoch": round(float(scheduled_epoch), 2),
        "scheduled_at": datetime.fromtimestamp(float(scheduled_epoch)).strftime("%Y-%m-%d %H:%M:%S"),
        "post_title": item.post_title,
        "description": item.description,
        "hashtags": list(item.hashtags),
        "caption": item.caption,
        "publish_id": "",
        "published_at": "",
        "attempts": 0,
        "last_error": "",
        "next_retry_epoch": 0.0,
        "source_batch_dir": item.source_batch_dir,
    }
    if post_mode:
        entry["post_mode"] = post_mode
    return entry


def _next_slot_anchor(qd: dict, platform: str, now: float, interval_sec: float) -> float:
    """Compute the earliest schedule epoch for `platform` respecting existing pending items & last upload."""
    if interval_sec <= 0.0:
        return now
    latest_pending = max(
        (
            float(e.get("scheduled_epoch") or 0.0)
            for e in qd["schedule"]
            if e.get("platform") == platform and e.get("status") in ACTIVE_QUEUE_STATUSES
        ),
        default=0.0,
    )
    if latest_pending > 0.0:
        return max(now, latest_pending + interval_sec)
    last_up = float(qd.get("last_uploaded_epoch", {}).get(platform) or 0.0)
    if last_up > 0.0 and (now - last_up) < interval_sec:
        return last_up + interval_sec
    return now


# ----------------------------------------------------------------------------- queue execution & background tick
def _execute_non_tiktok_entry(
    workspace: Path,
    cfg: dict,
    entry: dict,
    *,
    publish_at_epoch: float | None = None,
) -> tuple[str, str]:
    mp4 = Path(str(entry["mp4_path"]))
    item = tiktok.PostItem(
        index=1,
        stem=mp4.stem,
        mp4_path=mp4,
        post_title=str(entry.get("post_title") or mp4.stem),
        description=str(entry.get("description") or ""),
        hashtags=list(entry.get("hashtags") or []),
        caption=str(entry.get("caption") or ""),
        source_batch_dir=str(entry.get("source_batch_dir") or ""),
    )
    platform = str(entry["platform"])
    if platform == "youtube":
        return youtube_pub.publish_single_video(
            workspace, cfg, item, publish_at_epoch=publish_at_epoch, dry_run=False
        )
    if platform == "instagram":
        return instagram_pub.publish_single_video(workspace, cfg, item, dry_run=False)
    if platform == "buffer":
        eff_mode = str(entry.get("post_mode") or buffer_pub.buffer_cfg(cfg).get("post_mode") or "shareNow").strip()
        sched_iso: str | None = None
        if publish_at_epoch is not None:
            sched_iso = datetime.fromtimestamp(float(publish_at_epoch), tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            if eff_mode not in buffer_pub.POST_MODES:
                eff_mode = "customScheduled"
        elif eff_mode == "customScheduled":
            target_ep = max(float(entry.get("scheduled_epoch") or 0.0), time.time() + 120.0)
            sched_iso = datetime.fromtimestamp(target_ep, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return buffer_pub.publish_single_video(
            workspace, cfg, item, mode=eff_mode, scheduled_at=sched_iso, dry_run=False
        )
    raise ValueError(f"[publish] Unsupported non-TikTok platform in queue: {platform!r}")


def run_multi_platform_tick(
    workspace: Path,
    cfg: dict,
    *,
    output: Path | None = None,
    target_id: str | None = None,
    ignore_schedule_for_target: bool = False,
) -> list[dict]:
    """Process due pending YouTube Shorts & Instagram Reels entries from workspace/publish_queue.json.

    Processes at most 1 due item per platform per tick (or a single targeted entry if `target_id` is set).
    Returns a list of result dicts (`{"platform", "id", "file", "status", "publish_id", "error"}`).
    """
    _ = output
    ws = _resolve_root_ws(workspace)
    now = time.time()
    results: list[dict] = []

    candidates: list[dict] = []
    with _queue_lock(ws):
        qd = _load_queue_unlocked(ws)
        if target_id:
            for e in qd["schedule"]:
                if str(e.get("id") or "") == target_id and e.get("status") not in TERMINAL_PUBLISHED_STATUSES:
                    if ignore_schedule_for_target or float(e.get("scheduled_epoch") or 0.0) <= now + 5.0:
                        e["status"] = "uploading"
                        candidates.append(dict(e))
                    break
        else:
            for plat in NON_TIKTOK_PLATFORMS:
                due = [
                    e
                    for e in qd["schedule"]
                    if e.get("platform") == plat
                    and e.get("status") == "pending"
                    and max(float(e.get("scheduled_epoch") or 0.0), float(e.get("next_retry_epoch") or 0.0))
                    <= now + 5.0
                ]
                if due:
                    due.sort(key=lambda item: float(item.get("scheduled_epoch") or 0.0))
                    chosen = due[0]
                    chosen["status"] = "uploading"
                    candidates.append(dict(chosen))
        if candidates:
            _save_queue_unlocked(ws, qd)

    for entry in candidates:
        eid = str(entry["id"])
        plat = str(entry["platform"])
        fname = str(entry["file"])
        try:
            pub_id, final_status = _execute_non_tiktok_entry(ws, cfg, entry)
        except Exception as exc:
            err_msg = str(exc).strip() or exc.__class__.__name__
            new_attempts = int(entry.get("attempts") or 0) + 1
            transient = _is_transient_error(err_msg) and new_attempts < 3

            def _mark_err(qd: dict) -> None:
                for e in qd["schedule"]:
                    if e.get("id") == eid:
                        e["attempts"] = new_attempts
                        e["last_error"] = err_msg[:300]
                        if transient:
                            e["status"] = "pending"
                            e["next_retry_epoch"] = round(time.time() + 180.0 * new_attempts, 2)
                        else:
                            e["status"] = "failed"
                            e["next_retry_epoch"] = 0.0
                        break

            mutate_multi_queue(ws, _mark_err)
            print(f"[publish] {plat}: FAILED {fname}: {err_msg}")
            results.append(
                {
                    "platform": plat,
                    "id": eid,
                    "file": fname,
                    "status": "retry_scheduled" if transient else "failed",
                    "publish_id": "",
                    "error": err_msg,
                }
            )
            continue

        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        sig = str(entry.get("signature") or "")

        def _mark_ok(qd: dict) -> None:
            qd["history"].setdefault(plat, {})[sig] = {
                "file": fname,
                "publish_id": pub_id,
                "status": final_status,
                "published_at": now_iso,
                "post_title": entry.get("post_title", ""),
            }
            qd["last_uploaded_epoch"][plat] = round(time.time(), 2)
            for e in qd["schedule"]:
                if e.get("id") == eid:
                    e["status"] = final_status
                    e["publish_id"] = pub_id
                    e["published_at"] = now_iso
                    e["attempts"] = int(e.get("attempts") or 0) + 1
                    e["last_error"] = ""
                    e["next_retry_epoch"] = 0.0
                    break

        mutate_multi_queue(ws, _mark_ok)
        results.append(
            {
                "platform": plat,
                "id": eid,
                "file": fname,
                "status": "published",
                "publish_id": pub_id,
                "error": "",
            }
        )
    return results


# ----------------------------------------------------------------------------- unified orchestrator
def publish_multi_platform(
    workspace: Path,
    output: Path,
    cfg: dict,
    *,
    platforms: list[str],
    interval_minutes: float | None = None,
    only: set[int] | None = None,
    max_clips: int | None = None,
    force: bool = False,
    dry_run: bool = False,
    lang: str | None = None,
    mp4_paths: list[Path] | None = None,
    batch_sources: list[tuple[Path, str]] | None = None,
    tiktok_mode: str | None = None,
    tiktok_privacy: str | None = None,
    buffer_mode: str | None = None,
    blocking: bool = False,
) -> dict[str, dict]:
    """Publish, schedule, or dry-run rendered clips across any combination of TikTok, YouTube Shorts, Instagram Reels, and Buffer."""
    ws = _resolve_root_ws(workspace)
    selected = parse_platforms(platforms)
    if not selected:
        raise ValueError("[publish] No target platforms selected")

    items = tiktok.collect_post_items(
        ws,
        output,
        cfg,
        only=only,
        max_clips=max_clips,
        lang=lang,
        mp4_paths=mp4_paths,
        batch_sources=batch_sources,
    )
    if not items:
        raise RuntimeError(f"[publish] No rendered .mp4 clips found in {output}/")

    summary: dict[str, dict] = {}
    for plat in selected:
        eff_interval = (
            float(interval_minutes)
            if interval_minutes is not None
            else _platform_default_interval(plat, cfg)
        )
        interval_sec = max(0.0, eff_interval * 60.0)

        if plat == "tiktok":
            try:
                if dry_run:
                    entries, _ = tiktok.enqueue_clips(
                        ws,
                        output,
                        cfg,
                        interval_minutes=eff_interval,
                        only=only,
                        max_clips=max_clips,
                        post_mode=tiktok_mode,
                        privacy_level=tiktok_privacy,
                        force=force,
                        dry_run=True,
                        lang=lang,
                        mp4_paths=mp4_paths,
                        batch_sources=batch_sources,
                    )
                    summary["tiktok"] = {"status": "dry_run", "count": len(entries), "failed": 0}
                elif blocking:
                    pub, fail = tiktok.publish_clips(
                        ws,
                        output,
                        cfg,
                        interval_minutes=eff_interval,
                        only=only,
                        max_clips=max_clips,
                        post_mode=tiktok_mode,
                        privacy_level=tiktok_privacy,
                        force=force,
                        dry_run=False,
                        lang=lang,
                        mp4_paths=mp4_paths,
                        batch_sources=batch_sources,
                    )
                    summary["tiktok"] = {"status": "ok" if not fail else "partial", "count": len(pub), "failed": len(fail)}
                else:
                    import scheduler as sched_mod

                    entries, _ = tiktok.enqueue_clips(
                        ws,
                        output,
                        cfg,
                        interval_minutes=eff_interval,
                        only=only,
                        max_clips=max_clips,
                        post_mode=tiktok_mode,
                        privacy_level=tiktok_privacy,
                        force=force,
                        dry_run=False,
                        lang=lang,
                        mp4_paths=mp4_paths,
                        batch_sources=batch_sources,
                    )
                    now = time.time()
                    tick_failed = 0
                    if any(float(e.get("scheduled_epoch", 0)) <= now + 2.0 for e in entries):
                        res = sched_mod.run_queue_tick(ws, cfg, output=output)
                        if res.status == "failed":
                            tick_failed = 1
                    summary["tiktok"] = {
                        "status": "ok" if not tick_failed else "failed",
                        "count": len(entries),
                        "failed": tick_failed,
                    }
            except Exception as exc:
                print(f"[publish] tiktok error: {exc}")
                summary["tiktok"] = {"status": "failed", "count": 0, "failed": 1, "error": str(exc)}
            continue

        # YouTube Shorts & Instagram Reels
        now = time.time()
        snap = get_multi_queue_snapshot(ws)
        hist = snap["history"].get(plat, {})
        active_sigs = {
            str(e.get("signature") or "")
            for e in snap["schedule"]
            if e.get("platform") == plat and e.get("status") in ACTIVE_QUEUE_STATUSES
        }

        pending_items: list[tiktok.PostItem] = []
        skipped = 0
        for item in items:
            sig = tiktok._clip_signature(item.mp4_path)
            if not force and (sig in hist or sig in active_sigs):
                skipped += 1
                continue
            pending_items.append(item)

        if not pending_items:
            print(f"[publish] {plat}: all {len(items)} clip(s) already published/queued (use --force to resend)")
            summary[plat] = {"status": "skipped", "count": 0, "skipped": skipped, "failed": 0}
            continue

        anchor = _next_slot_anchor(snap, plat, now, interval_sec)
        planned_slots = [anchor + idx * interval_sec for idx in range(len(pending_items))]

        if dry_run:
            print(
                f"\n[publish] [{plat.upper()} DRY-RUN] {len(pending_items)} clip(s), "
                f"interval={tiktok.format_interval(eff_interval)}"
            )
            dry_failed = 0
            for item, slot_ep in zip(pending_items, planned_slots):
                when = datetime.fromtimestamp(slot_ep).strftime("%Y-%m-%d %H:%M:%S")
                prev = format_platform_preview(plat, item, cfg)
                if plat == "youtube":
                    mode_tag = "native publishAt" if (prev["native_schedule"] and slot_ep > now + 60) else "immediate/queue"
                    print(f"  - {item.mp4_path.name} @ {when} ({mode_tag})")
                    print(f"    Title: {prev['title']}")
                    print(f"    Tags:  {', '.join(prev['tags'][:8])}")
                elif plat == "buffer":
                    eff_buf_mode = (buffer_mode or prev["post_mode"] or "shareNow").strip()
                    sched_iso = (
                        datetime.fromtimestamp(max(slot_ep, now + 120.0), tz=timezone.utc).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        )
                        if eff_buf_mode == "customScheduled"
                        else None
                    )
                    b_st = buffer_pub.get_status(ws, cfg)
                    if b_st["configured"] or selected == ["buffer"]:
                        try:
                            buffer_pub.publish_item(
                                item,
                                cfg,
                                ws,
                                mode=eff_buf_mode,
                                scheduled_at=sched_iso,
                                dry_run=True,
                            )
                        except Exception as exc:
                            print(f"[buffer] [DRY-RUN] validation error: {exc}")
                            dry_failed += 1
                    else:
                        print(
                            f"  - {item.mp4_path.name} @ {when} "
                            f"(mode={eff_buf_mode}, channel={prev['channel_id'] or 'not configured'})"
                        )
                        first_line = prev["caption"].splitlines()[0] if prev["caption"] else ""
                        print(f"    Caption: {first_line[:90]}")
                else:
                    print(
                        f"  - {item.mp4_path.name} @ {when} "
                        f"(hosting={prev['hosting_mode']}, share_to_feed={prev['share_to_feed']})"
                    )
                    first_line = prev["caption"].splitlines()[0] if prev["caption"] else ""
                    print(f"    Caption: {first_line[:90]}")
            summary[plat] = {
                "status": "failed" if dry_failed else "dry_run",
                "count": len(pending_items) - dry_failed,
                "skipped": skipped,
                "failed": dry_failed,
            }
            continue

        # Buffer native customScheduled mode: upload & schedule directly on Buffer servers
        bcfg = buffer_pub.buffer_cfg(cfg)
        eff_buf_mode = (buffer_mode or str(bcfg.get("post_mode") or "shareNow")).strip()
        if plat == "buffer" and eff_buf_mode == "customScheduled":
            ok_cnt = 0
            fail_cnt = 0
            for item, slot_ep in zip(pending_items, planned_slots):
                target_ep = max(slot_ep, time.time() + 120.0)
                due_iso = datetime.fromtimestamp(target_ep, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                entry = _build_entry("buffer", item, target_ep, status="uploading", post_mode="customScheduled")
                try:
                    post_id, final_st = buffer_pub.publish_single_video(
                        ws, cfg, item, mode="customScheduled", scheduled_at=due_iso, dry_run=False
                    )
                    now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    entry["status"] = final_st
                    entry["publish_id"] = post_id
                    entry["published_at"] = now_iso
                    entry["attempts"] = 1

                    def _record_buf(qd: dict, ent=entry, s_sig=entry["signature"]) -> None:
                        qd["history"].setdefault("buffer", {})[s_sig] = {
                            "file": ent["file"],
                            "publish_id": ent["publish_id"],
                            "status": ent["status"],
                            "published_at": ent["published_at"],
                            "post_title": ent["post_title"],
                        }
                        qd["last_uploaded_epoch"]["buffer"] = round(time.time(), 2)
                        qd["schedule"].append(ent)

                    mutate_multi_queue(ws, _record_buf)
                    ok_cnt += 1
                except Exception as exc:
                    err_msg = str(exc).strip() or exc.__class__.__name__
                    entry["status"] = "failed"
                    entry["last_error"] = err_msg[:300]
                    entry["attempts"] = 1
                    mutate_multi_queue(ws, lambda qd, ent=entry: qd["schedule"].append(ent))
                    print(f"[publish] buffer FAILED {item.mp4_path.name}: {err_msg}")
                    fail_cnt += 1
            summary["buffer"] = {
                "status": "ok" if not fail_cnt else ("partial" if ok_cnt else "failed"),
                "count": ok_cnt,
                "skipped": skipped,
                "failed": fail_cnt,
            }
            continue

        # YouTube native publishAt mode: upload directly with YouTube-side scheduling so machine can sleep/shut down
        ycfg = youtube_pub.youtube_cfg(cfg)
        if plat == "youtube" and bool(ycfg.get("use_native_schedule", True)):
            ok_cnt = 0
            fail_cnt = 0
            for item, slot_ep in zip(pending_items, planned_slots):
                pub_at = slot_ep if slot_ep > now + 60.0 else None
                entry = _build_entry("youtube", item, slot_ep, status="uploading")
                try:
                    vid_id, final_st = youtube_pub.publish_single_video(
                        ws, cfg, item, publish_at_epoch=pub_at, dry_run=False
                    )
                    now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    entry["status"] = final_st
                    entry["publish_id"] = vid_id
                    entry["published_at"] = now_iso
                    entry["attempts"] = 1

                    def _record_yt(qd: dict, ent=entry, s_sig=entry["signature"]) -> None:
                        qd["history"].setdefault("youtube", {})[s_sig] = {
                            "file": ent["file"],
                            "publish_id": ent["publish_id"],
                            "status": ent["status"],
                            "published_at": ent["published_at"],
                            "post_title": ent["post_title"],
                        }
                        qd["last_uploaded_epoch"]["youtube"] = round(time.time(), 2)
                        qd["schedule"].append(ent)

                    mutate_multi_queue(ws, _record_yt)
                    ok_cnt += 1
                except Exception as exc:
                    err_msg = str(exc).strip() or exc.__class__.__name__
                    entry["status"] = "failed"
                    entry["last_error"] = err_msg[:300]
                    entry["attempts"] = 1
                    mutate_multi_queue(ws, lambda qd, ent=entry: qd["schedule"].append(ent))
                    print(f"[publish] youtube FAILED {item.mp4_path.name}: {err_msg}")
                    fail_cnt += 1
            summary["youtube"] = {
                "status": "ok" if not fail_cnt else ("partial" if ok_cnt else "failed"),
                "count": ok_cnt,
                "skipped": skipped,
                "failed": fail_cnt,
            }
            continue

        # Persistent queue path (Instagram Reels, Buffer shareNow/addToQueue, or YouTube when use_native_schedule=False)
        entry_mode = eff_buf_mode if plat == "buffer" else ""
        new_entries = [
            _build_entry(plat, item, slot_ep, status="pending", post_mode=entry_mode)
            for item, slot_ep in zip(pending_items, planned_slots)
        ]
        mutate_multi_queue(ws, lambda qd, ents=new_entries: qd["schedule"].extend(ents))
        print(
            f"[publish] {plat}: enqueued {len(new_entries)} clip(s) into workspace/{MULTI_QUEUE_FILENAME} "
            f"(interval={tiktok.format_interval(eff_interval)})"
        )

        # Immediately process any due-now item(s)
        due_failed = 0
        if blocking:
            for ent in new_entries:
                wait_s = float(ent["scheduled_epoch"]) - time.time()
                if wait_s > 0:
                    print(f"[publish] {plat}: waiting {int(wait_s)}s for {ent['file']}...")
                    time.sleep(wait_s)
                res_list = run_multi_platform_tick(
                    ws, cfg, output=output, target_id=ent["id"], ignore_schedule_for_target=True
                )
                if any(r["status"] == "failed" for r in res_list):
                    due_failed += 1
        elif any(float(e["scheduled_epoch"]) <= time.time() + 5.0 for e in new_entries):
            res_list = run_multi_platform_tick(ws, cfg, output=output)
            due_failed = sum(1 for r in res_list if r["platform"] == plat and r["status"] == "failed")

        summary[plat] = {
            "status": "ok" if not due_failed else "partial",
            "count": len(new_entries),
            "skipped": skipped,
            "failed": due_failed,
        }

    return summary


# ----------------------------------------------------------------------------- unified account & queue status
def get_all_platform_statuses(
    workspace: Path, cfg: dict, *, verify_remote: bool = False
) -> dict[str, dict]:
    """Return status snapshot across TikTok, YouTube Shorts, and Instagram Reels (never exposes secrets)."""
    ws = _resolve_root_ws(workspace)
    statuses: dict[str, dict] = {}

    # TikTok (read-only delegation to untouched tiktok.py)
    try:
        tt_acc = tiktok.get_account_status(ws, cfg, verify_remote=verify_remote)
        statuses["tiktok"] = {
            "connected": tt_acc is not None,
            "label": tt_acc.label if tt_acc else "not connected",
            "detail": f"mode={cfg.get('tiktok', {}).get('post_mode', 'direct')}",
        }
    except Exception as exc:
        statuses["tiktok"] = {"connected": False, "label": "error", "detail": str(exc)[:120]}

    # YouTube Shorts
    try:
        yt_acc = youtube_pub.get_account_status(ws, cfg, verify_remote=verify_remote)
        ycfg = youtube_pub.youtube_cfg(cfg)
        statuses["youtube"] = {
            "connected": yt_acc is not None,
            "label": yt_acc.label if yt_acc else "not connected",
            "detail": f"privacy={ycfg.get('privacy_status', 'public')}, native_sched={ycfg.get('use_native_schedule', True)}",
        }
    except Exception as exc:
        statuses["youtube"] = {"connected": False, "label": "error", "detail": str(exc)[:120]}

    # Instagram Reels
    try:
        ig_acc = instagram_pub.get_account_status(ws, cfg, verify_remote=verify_remote)
        icfg = instagram_pub.instagram_cfg(cfg)
        statuses["instagram"] = {
            "connected": ig_acc is not None,
            "label": ig_acc.label if ig_acc else "not configured",
            "detail": f"hosting={icfg.get('hosting_mode', 'none')}, share_to_feed={icfg.get('share_to_feed', True)}",
        }
    except Exception as exc:
        statuses["instagram"] = {"connected": False, "label": "error", "detail": str(exc)[:120]}

    # Buffer (Public TikTok / Multi-Channel)
    try:
        bst = buffer_pub.get_status(ws, cfg)
        if bst["configured"]:
            b_label = f"channel {bst['channel_id'][:14]}"
        elif bst["has_api_key"]:
            b_label = "API key saved (no channel)"
        else:
            b_label = "not configured"
        statuses["buffer"] = {
            "connected": bool(bst["configured"]),
            "label": b_label,
            "detail": f"mode={bst['post_mode']}, enabled={bst['enabled']}",
            "has_api_key": bst["has_api_key"],
            "api_key_hint": bst["api_key_hint"],
            "enabled": bst["enabled"],
            "organization_id": bst["organization_id"],
            "channel_id": bst["channel_id"],
            "post_mode": bst["post_mode"],
        }
    except Exception as exc:
        statuses["buffer"] = {"connected": False, "label": "error", "detail": str(exc)[:120]}

    return statuses


def print_publish_status(
    workspace: Path, cfg: dict, output: Path | None = None, *, verify_remote: bool = False
) -> None:
    _ = output
    ws = _resolve_root_ws(workspace)
    st = get_all_platform_statuses(ws, cfg, verify_remote=verify_remote)
    mq = get_multi_queue_snapshot(ws)
    sched = mq.get("schedule", [])
    yt_hist = len(mq.get("history", {}).get("youtube", {}))
    ig_hist = len(mq.get("history", {}).get("instagram", {}))
    buf_hist = len(mq.get("history", {}).get("buffer", {}))

    print("[publish] Multi-Platform Status:")
    for plat, title in (
        ("tiktok", "TikTok"),
        ("youtube", "YouTube Shorts"),
        ("instagram", "Instagram Reels"),
        ("buffer", "Buffer"),
    ):
        info = st[plat]
        mark = "CONNECTED" if info["connected"] else "OFFLINE"
        print(f"  - {title:<16} [{mark:<9}] {info['label']} ({info['detail']})")

    pend = sum(1 for e in sched if e.get("status") == "pending")
    done = sum(1 for e in sched if e.get("status") in TERMINAL_PUBLISHED_STATUSES)
    fail = sum(1 for e in sched if e.get("status") == "failed")
    print(
        f"[publish] Multi-platform queue ({queue_path(ws).name}): "
        f"{pend} pending, {done} published/scheduled, {fail} failed "
        f"(history: yt={yt_hist}, ig={ig_hist}, buf={buf_hist})"
    )
