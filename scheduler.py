"""Non-blocking TikTok background queue worker, Linux systemd --user timer setup, and batch cache cleanup.

Designed to run periodically (e.g., every 3 minutes via auto-clipper-scheduler.timer) or on demand (--queue-tick):
  - Acquires a non-blocking singleton lock (workspace/.scheduler_tick.lock) so ticks never overlap
  - Publishes at most 1 due pending clip per tick, preventing burst uploads after sleep/power-off
  - Shifts remaining overdue clips forward by interval_minutes (catch-up policy)
  - Retries transient network / 5xx / rate-limit errors with exponential backoff up to max_retries
  - Optionally deletes heavy batch media caches (source.mp4, audio.wav, temp_clip_*.mp4) once a batch video's
    clips have all finished publishing, without ever touching output/, tiktok_auth.json, or tiktok_queue.json
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import time
from typing import Iterator

import requests

from clip_finder import compose_tiktok_caption, normalize_hashtags
import oauth_secrets
import publisher
import tiktok

PROJECT_ROOT = Path(__file__).resolve().parent
TICK_LOCK_FILENAME = ".scheduler_tick.lock"
SCHEDULER_LOG_FILENAME = "scheduler.log"
DEFAULT_LOG_MAX_BYTES = 2 * 1024 * 1024  # ~2 MB cap
TRIM_LOG_TARGET_BYTES = 1536 * 1024      # keep newest 1.5 MB on rotation

SYSTEMD_SERVICE_NAME = "auto-clipper-scheduler.service"
SYSTEMD_TIMER_NAME = "auto-clipper-scheduler.timer"

PROTECTED_FILENAMES = frozenset(
    {
        tiktok.AUTH_FILENAME,
        tiktok.QUEUE_FILENAME,
        tiktok.QUEUE_LOCK_FILENAME,
        oauth_secrets.SECRETS_FILENAME,
        "youtube_auth.json",
        "instagram_auth.json",
        "buffer_auth.json",
        publisher.MULTI_QUEUE_FILENAME,
        publisher.MULTI_QUEUE_LOCK_FILENAME,
        "llm_keys.json",
        "creator_profiles.json",
        "config.local.json",
        "ui_state.json",
        "face_refs",
        "models",
        TICK_LOCK_FILENAME,
        SCHEDULER_LOG_FILENAME,
    }
)
ALL_TERMINAL_PUBLISHED_STATUSES = frozenset(tiktok.TERMINAL_PUBLISHED_STATUSES) | frozenset(
    publisher.TERMINAL_PUBLISHED_STATUSES
)
UNRESOLVED_QUEUE_STATUSES = frozenset({"pending", "uploading", "failed"})
HEAVY_BATCH_GLOBS = ("source.*", "audio.wav", "temp_clip_*.mp4", "_tmp_cover_*.mp4")
TRANSIENT_ERROR_TOKENS = (
    "timeout",
    "timed out",
    "connection",
    "temporarily",
    "rate_limit",
    "too many requests",
    "http 429",
    "http 500",
    "http 502",
    "http 503",
    "http 504",
    "reset by peer",
    "network",
)


@dataclass
class TickResult:
    status: str  # "published", "idle", "waiting", "spacing", "retry_scheduled", "failed", "locked"
    item_id: str = ""
    file: str = ""
    publish_id: str = ""
    final_status: str = ""
    rescheduled_overdue: int = 0
    cleaned_batches: int = 0
    freed_bytes: int = 0
    error: str = ""


# ----------------------------------------------------------------------------- paths, logging & tick lock
def _resolve_ws(workspace: Path) -> Path:
    ws = Path(workspace).expanduser()
    if not ws.is_absolute():
        ws = PROJECT_ROOT / ws
    return ws.resolve()


def scheduler_log_path(workspace: Path) -> Path:
    return _resolve_ws(workspace) / SCHEDULER_LOG_FILENAME


def _format_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


def _scheduler_settings(cfg: dict) -> dict:
    tcfg = cfg.get("tiktok", {})
    raw_sub = tcfg.get("scheduler")
    scfg = raw_sub if isinstance(raw_sub, dict) else (
        cfg.get("scheduler") if isinstance(cfg.get("scheduler"), dict) else {}
    )
    default_interval = tiktok.parse_interval_minutes(tcfg.get("publish_interval_minutes", 180))
    missed_gap = float(
        scfg.get("reschedule_missed_gap_minutes", default_interval if default_interval > 0 else 30.0)
    )
    default_spacing = min(5.0, missed_gap) if missed_gap > 0 else 0.5
    min_spacing = max(0.0, float(scfg.get("min_spacing_minutes", default_spacing)))
    max_retries = max(1, int(scfg.get("max_retries", 3)))
    log_max_bytes = max(256 * 1024, int(scfg.get("log_max_bytes", DEFAULT_LOG_MAX_BYTES)))
    return {
        "default_interval_minutes": default_interval,
        "reschedule_missed_gap_minutes": max(0.0, missed_gap),
        "min_spacing_minutes": min_spacing,
        "max_retries": max_retries,
        "log_max_bytes": log_max_bytes,
    }


def log_scheduler(
    workspace: Path,
    message: str,
    *,
    also_print: bool = True,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
) -> None:
    """Append a timestamped line to workspace/scheduler.log (capping size at ~2 MB) and optionally print."""
    if also_print:
        print(f"[scheduler] {message}")
    log_file = scheduler_log_path(workspace)
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        if log_file.exists() and log_file.stat().st_size >= max_bytes:
            data = log_file.read_bytes()
            keep_from = max(0, len(data) - TRIM_LOG_TARGET_BYTES)
            nl_pos = data.find(b"\n", keep_from)
            trimmed = data[nl_pos + 1 :] if nl_pos != -1 else data[keep_from:]
            tmp = log_file.with_name(f".{log_file.name}.{os.getpid()}.tmp")
            tmp.write_bytes(trimmed)
            os.replace(tmp, log_file)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] [scheduler] {message}\n")
    except OSError:
        pass


@contextmanager
def _tick_singleton_lock(workspace: Path) -> Iterator[bool]:
    """Acquire non-blocking singleton worker lock (workspace/.scheduler_tick.lock)."""
    ws = _resolve_ws(workspace)
    ws.mkdir(parents=True, exist_ok=True)
    lock_file = ws / TICK_LOCK_FILENAME
    fh = lock_file.open("a+", encoding="utf-8")
    acquired = False
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


# ----------------------------------------------------------------------------- error classification
def _is_transient_error(exc: BaseException) -> bool:
    if isinstance(exc, requests.RequestException):
        return True
    msg = str(exc).lower()
    if any(
        perm in msg
        for perm in (
            "no tiktok account connected",
            "login has expired",
            "token refresh failed",
            "rejected the video",
            "file not found",
            "privacy level",
            "credentials are not configured",
        )
    ):
        return False
    return any(tok in msg for tok in TRANSIENT_ERROR_TOKENS)


# ----------------------------------------------------------------------------- background queue tick
def run_queue_tick(
    workspace: Path,
    cfg: dict,
    *,
    output: Path | None = None,
    target_id: str | None = None,
    ignore_schedule_for_target: bool = False,
    quiet_when_idle: bool = False,
) -> TickResult:
    """Process at most 1 due pending clip in workspace/tiktok_queue.json safely and non-blockingly."""
    ws = _resolve_ws(workspace)
    if output is None:
        out_rel = Path(cfg.get("paths", {}).get("output", "output")).expanduser()
        output = out_rel if out_rel.is_absolute() else (PROJECT_ROOT / out_rel)
    output = output.resolve()

    tcfg = cfg.get("tiktok", {})
    settings = _scheduler_settings(cfg)
    max_retries = settings["max_retries"]
    missed_gap_sec = settings["reschedule_missed_gap_minutes"] * 60.0
    min_spacing_sec = settings["min_spacing_minutes"] * 60.0
    log_max = settings["log_max_bytes"]

    with _tick_singleton_lock(ws) as acquired:
        if not acquired:
            log_scheduler(ws, "another queue tick is already running — exiting cleanly", max_bytes=log_max)
            return TickResult(status="locked")

        now = time.time()
        chosen_snapshot: dict | None = None
        shifted_notes: list[str] = []
        early_status = "idle"
        wait_detail = ""

        with tiktok.queue_lock(ws):
            qdata = tiktok._load_queue_unlocked(ws, output=output, tcfg=tcfg)
            schedule: list[dict] = qdata["schedule"]
            dirty = False

            # Crash recovery: since we hold _tick_singleton_lock, no upload is currently in progress
            for entry in schedule:
                if entry.get("status") == "uploading":
                    prev_att = int(entry.get("attempts", 0))
                    if prev_att >= max_retries:
                        entry["status"] = "failed"
                        entry["last_error"] = "Interrupted mid-upload (max retries reached)"
                    else:
                        entry["status"] = "pending"
                        entry["last_error"] = "Recovered after interrupted upload"
                    dirty = True

            if target_id:
                cand = next((e for e in schedule if e.get("id") == target_id), None)
                if cand is None:
                    if dirty:
                        tiktok._save_queue_unlocked(ws, qdata)
                    raise ValueError(f"Queue item id={target_id!r} not found in {tiktok.QUEUE_FILENAME}")
                if cand.get("status") in tiktok.TERMINAL_PUBLISHED_STATUSES:
                    if dirty:
                        tiktok._save_queue_unlocked(ws, qdata)
                    print(f"[scheduler] item {cand['file']} ({target_id}) is already published ({cand['status']})")
                    return TickResult(status="idle", item_id=target_id, file=cand["file"])
                if not ignore_schedule_for_target and float(cand.get("scheduled_epoch", 0)) > now:
                    early_status = "waiting"
                else:
                    cand["status"] = "uploading"
                    cand["next_retry_epoch"] = 0.0
                    chosen_snapshot = dict(cand)
                    dirty = True
            else:
                pending_all = [e for e in schedule if e.get("status") == "pending"]
                if not pending_all:
                    if dirty:
                        tiktok._save_queue_unlocked(ws, qdata)
                    if not quiet_when_idle:
                        print("[scheduler] queue tick: no pending clips in queue")
                    return TickResult(status="idle")

                last_up = float(qdata.get("last_uploaded_epoch") or 0.0)
                if last_up > 0 and min_spacing_sec > 0 and (now - last_up) < min_spacing_sec:
                    rem_sec = int(round(min_spacing_sec - (now - last_up)))
                    if dirty:
                        tiktok._save_queue_unlocked(ws, qdata)
                    print(
                        f"[scheduler] minimum post spacing active ({rem_sec}s remaining before next upload)"
                    )
                    return TickResult(status="spacing")

                due = [
                    e
                    for e in pending_all
                    if float(e.get("scheduled_epoch", 0.0)) <= now
                    and float(e.get("next_retry_epoch", 0.0) or 0.0) <= now
                ]
                due.sort(key=lambda e: (float(e.get("scheduled_epoch", 0.0)), str(e.get("created_at", ""))))

                if not due:
                    next_ep = min(
                        max(float(e.get("scheduled_epoch", 0.0)), float(e.get("next_retry_epoch", 0.0) or 0.0))
                        for e in pending_all
                    )
                    next_iso = datetime.fromtimestamp(next_ep).strftime("%Y-%m-%d %H:%M:%S")
                    wait_detail = f"{len(pending_all)} pending clip(s); next due at {next_iso}"
                    early_status = "waiting"
                else:
                    chosen = due[0]
                    chosen["status"] = "uploading"
                    dirty = True

                    # Catch-up policy: if multiple clips became overdue while PC was off/asleep, publish the
                    # oldest one now and ripple remaining overdue/colliding clips forward by missed_gap_sec
                    other_overdue = [e for e in pending_all if e is not chosen and float(e.get("scheduled_epoch", 0.0)) <= now]
                    if other_overdue and missed_gap_sec > 0:
                        remaining_pending = sorted(
                            (e for e in pending_all if e is not chosen),
                            key=lambda e: (float(e.get("scheduled_epoch", 0.0)), str(e.get("created_at", ""))),
                        )
                        anchor = now
                        for rem in remaining_pending:
                            cur_ep = float(rem.get("scheduled_epoch", 0.0))
                            if cur_ep < anchor + missed_gap_sec:
                                new_ep = round(anchor + missed_gap_sec, 2)
                                new_iso = datetime.fromtimestamp(new_ep).strftime("%Y-%m-%d %H:%M:%S")
                                rem["scheduled_epoch"] = new_ep
                                rem["scheduled_at"] = new_iso
                                shifted_notes.append(f"{rem['file']} -> {new_iso}")
                                anchor = new_ep
                            else:
                                anchor = cur_ep

                    chosen_snapshot = dict(chosen)

            if dirty:
                tiktok._save_queue_unlocked(ws, qdata)

        if shifted_notes:
            log_scheduler(
                ws,
                f"catch-up policy rescheduled {len(shifted_notes)} overdue/colliding clip(s): "
                + ", ".join(shifted_notes),
                max_bytes=log_max,
            )

        if chosen_snapshot is None:
            if early_status == "waiting" and not quiet_when_idle:
                print(f"[scheduler] queue tick: {wait_detail}")
            return TickResult(status=early_status)

        entry_id = str(chosen_snapshot["id"])
        file_name = str(chosen_snapshot["file"])
        mp4_str = str(chosen_snapshot.get("mp4_path") or "")
        mp4_path = Path(mp4_str) if mp4_str else (output / file_name)
        if not mp4_path.exists() and (output / file_name).exists():
            mp4_path = (output / file_name).resolve()

        if not mp4_path.is_file():
            err_msg = f"Rendered MP4 file not found: {mp4_path}"

            def _fail_missing(qd: dict) -> None:
                for e in qd["schedule"]:
                    if e.get("id") == entry_id:
                        e["status"] = "failed"
                        e["attempts"] = int(e.get("attempts", 0)) + 1
                        e["last_error"] = err_msg
                        e["next_retry_epoch"] = 0.0
                        break

            tiktok.mutate_queue(ws, _fail_missing, output=output, tcfg=tcfg)
            log_scheduler(ws, f"FAILED {file_name} ({entry_id}): {err_msg}", max_bytes=log_max)
            return TickResult(
                status="failed",
                item_id=entry_id,
                file=file_name,
                rescheduled_overdue=len(shifted_notes),
                error=err_msg,
            )

        # Refresh social copy from sidecar .post.json if user edited it after queueing
        post_title = str(chosen_snapshot.get("post_title") or file_name)
        description = str(chosen_snapshot.get("description") or "")
        hashtags = normalize_hashtags(chosen_snapshot.get("hashtags") or [], max_tags=12)
        post_json = mp4_path.with_name(f"{mp4_path.stem}.post.json")
        if post_json.is_file():
            try:
                sidecar = json.loads(post_json.read_text(encoding="utf-8"))
                if sidecar.get("post_title"):
                    post_title = str(sidecar["post_title"])
                if sidecar.get("description"):
                    description = str(sidecar["description"])
                if sidecar.get("hashtags"):
                    hashtags = normalize_hashtags(sidecar["hashtags"], max_tags=12)
            except (OSError, ValueError):
                pass
        caption = compose_tiktok_caption(
            {"post_title": post_title, "description": description, "hashtags": hashtags}
        )

        post_item = tiktok.PostItem(
            index=1,
            stem=mp4_path.stem,
            mp4_path=mp4_path,
            post_title=post_title,
            description=description,
            hashtags=hashtags,
            caption=caption,
            source_batch_dir=str(chosen_snapshot.get("source_batch_dir") or ""),
        )
        mode = str(chosen_snapshot.get("post_mode") or tcfg.get("post_mode", "direct"))
        privacy = str(chosen_snapshot.get("privacy_level") or tcfg.get("privacy_level", "PUBLIC_TO_EVERYONE"))

        log_scheduler(
            ws,
            f"uploading due clip {file_name} (id={entry_id}, mode={mode}, attempt={int(chosen_snapshot.get('attempts', 0)) + 1}/{max_retries})",
            max_bytes=log_max,
        )

        try:
            pub_id, final_status = tiktok.publish_single_video(
                ws, cfg, post_item, post_mode=mode, privacy_level=privacy
            )
        except Exception as exc:
            tt_key, tt_secret, _ = tiktok.resolve_tiktok_credentials(tcfg, workspace=ws)
            raw_err = str(exc).strip() or exc.__class__.__name__
            err_msg = tiktok._sanitize_error(raw_err, (tt_key, tt_secret))
            new_attempts = int(chosen_snapshot.get("attempts", 0)) + 1
            transient = _is_transient_error(exc)

            if transient and new_attempts < max_retries:
                backoff_sec = min(3600, 120 * (2 ** (new_attempts - 1)))
                retry_ep = round(time.time() + backoff_sec, 2)
                retry_iso = datetime.fromtimestamp(retry_ep).strftime("%Y-%m-%d %H:%M:%S")

                def _schedule_retry(qd: dict) -> None:
                    for e in qd["schedule"]:
                        if e.get("id") == entry_id:
                            e["status"] = "pending"
                            e["attempts"] = new_attempts
                            e["last_error"] = err_msg
                            e["next_retry_epoch"] = retry_ep
                            break

                tiktok.mutate_queue(ws, _schedule_retry, output=output, tcfg=tcfg)
                log_scheduler(
                    ws,
                    f"transient error on {file_name} (attempt {new_attempts}/{max_retries}): {err_msg} "
                    f"— retry scheduled after {retry_iso}",
                    max_bytes=log_max,
                )
                return TickResult(
                    status="retry_scheduled",
                    item_id=entry_id,
                    file=file_name,
                    rescheduled_overdue=len(shifted_notes),
                    error=err_msg,
                )

            def _mark_failed(qd: dict) -> None:
                for e in qd["schedule"]:
                    if e.get("id") == entry_id:
                        e["status"] = "failed"
                        e["attempts"] = new_attempts
                        e["last_error"] = err_msg
                        e["next_retry_epoch"] = 0.0
                        break

            tiktok.mutate_queue(ws, _mark_failed, output=output, tcfg=tcfg)
            log_scheduler(
                ws,
                f"FAILED {file_name} after {new_attempts} attempt(s): {err_msg}",
                max_bytes=log_max,
            )
            return TickResult(
                status="failed",
                item_id=entry_id,
                file=file_name,
                rescheduled_overdue=len(shifted_notes),
                error=err_msg,
            )

        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        sig = tiktok._clip_signature(mp4_path)

        def _mark_published(qd: dict) -> None:
            qd["history"][sig] = {
                "file": file_name,
                "publish_id": pub_id,
                "status": final_status,
                "published_at": now_iso,
                "post_title": post_title,
            }
            qd["last_uploaded_epoch"] = round(time.time(), 2)
            for e in qd["schedule"]:
                if e.get("id") == entry_id:
                    e["status"] = final_status
                    e["publish_id"] = pub_id
                    e["published_at"] = now_iso
                    e["post_title"] = post_title
                    e["description"] = description
                    e["hashtags"] = hashtags
                    e["caption"] = caption
                    e["attempts"] = int(e.get("attempts", 0)) + 1
                    e["last_error"] = ""
                    e["next_retry_epoch"] = 0.0
                    break

        tiktok.mutate_queue(ws, _mark_published, output=output, tcfg=tcfg)
        log_scheduler(
            ws,
            f"published {file_name} OK (publish_id={pub_id}, status={final_status})",
            max_bytes=log_max,
        )

        cleaned_cnt = 0
        freed_b = 0
        if bool(cfg.get("maintenance", {}).get("auto_clean_batch_cache", False)):
            cleaned_cnt, freed_b, _ = clean_batch_media_caches(ws, cfg, output=output, manual=False)
            if freed_b > 0:
                log_scheduler(
                    ws,
                    f"auto-cleaned heavy source cache in {cleaned_cnt} completed batch folder(s) "
                    f"(freed {_format_bytes(freed_b)})",
                    max_bytes=log_max,
                )

        return TickResult(
            status="published",
            item_id=entry_id,
            file=file_name,
            publish_id=pub_id,
            final_status=final_status,
            rescheduled_overdue=len(shifted_notes),
            cleaned_batches=cleaned_cnt,
            freed_bytes=freed_b,
        )


# ----------------------------------------------------------------------------- queue management actions
def get_queue_snapshot(workspace: Path, cfg: dict, output: Path | None = None) -> dict:
    ws = _resolve_ws(workspace)
    if output is None:
        out_rel = Path(cfg.get("paths", {}).get("output", "output")).expanduser()
        output = out_rel if out_rel.is_absolute() else (PROJECT_ROOT / out_rel)
    return tiktok._load_queue(ws, output=output.resolve(), tcfg=cfg.get("tiktok", {}))


def clear_failed_entries(workspace: Path, cfg: dict, output: Path | None = None) -> int:
    """Remove failed/cancelled/dry_run entries from schedule while preserving history and pending items."""
    ws = _resolve_ws(workspace)
    tcfg = cfg.get("tiktok", {})

    def _prune(qd: dict) -> int:
        before = len(qd["schedule"])
        qd["schedule"] = [
            e for e in qd["schedule"] if e.get("status") not in ("failed", "cancelled", "dry_run")
        ]
        return before - len(qd["schedule"])

    removed = int(tiktok.mutate_queue(ws, _prune, output=output, tcfg=tcfg))  # type: ignore[arg-type]
    if removed:
        log_scheduler(ws, f"cleared {removed} failed/cancelled queue item(s)")
    return removed


def remove_queue_entry(workspace: Path, item_id: str, cfg: dict | None = None, output: Path | None = None) -> bool:
    """Remove a single entry from schedule by id (never alters history)."""
    ws = _resolve_ws(workspace)
    tcfg = (cfg or {}).get("tiktok", {})

    def _remove(qd: dict) -> bool:
        before = len(qd["schedule"])
        qd["schedule"] = [e for e in qd["schedule"] if e.get("id") != item_id]
        return len(qd["schedule"]) < before

    return bool(tiktok.mutate_queue(ws, _remove, output=output, tcfg=tcfg))


def retry_queue_entry(
    workspace: Path,
    item_id: str,
    *,
    schedule_now: bool = True,
    cfg: dict | None = None,
    output: Path | None = None,
) -> bool:
    """Reset a failed/cancelled queue item back to 'pending' with attempts=0."""
    ws = _resolve_ws(workspace)
    tcfg = (cfg or {}).get("tiktok", {})
    now = time.time()

    def _retry(qd: dict) -> bool:
        for e in qd["schedule"]:
            if e.get("id") == item_id:
                e["status"] = "pending"
                e["attempts"] = 0
                e["last_error"] = ""
                e["next_retry_epoch"] = 0.0
                if schedule_now or float(e.get("scheduled_epoch") or 0.0) <= 0:
                    e["scheduled_epoch"] = round(now, 2)
                    e["scheduled_at"] = datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S")
                return True
        return False

    return bool(tiktok.mutate_queue(ws, _retry, output=output, tcfg=tcfg))


def parse_reschedule_spec(spec: str, now: float | None = None) -> float:
    """Parse 'now', '+30m', '2h', 'HH:MM', or 'YYYY-MM-DD HH:MM[:SS]' into a UNIX epoch timestamp."""
    base_now = time.time() if now is None else now
    clean = str(spec or "").strip()
    if not clean:
        raise ValueError("Empty schedule time")
    if clean.lower() in ("now", "0", "0m", "immediate"):
        return base_now
    if clean.startswith("+") or any(clean.lower().endswith(u) for u in ("m", "min", "h", "hr", "d", "s")):
        rel = clean.lstrip("+").strip()
        minutes = tiktok.parse_interval_minutes(rel)
        return base_now + minutes * 60.0

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            dt = datetime.strptime(clean, fmt)
            return dt.timestamp()
        except ValueError:
            pass

    try:
        t_only = datetime.strptime(clean, "%H:%M")
        now_dt = datetime.fromtimestamp(base_now)
        candidate = now_dt.replace(hour=t_only.hour, minute=t_only.minute, second=0, microsecond=0)
        if candidate.timestamp() <= base_now - 30:
            candidate += timedelta(days=1)
        return candidate.timestamp()
    except ValueError:
        pass

    # Fallback: plain number of minutes from now
    minutes = tiktok.parse_interval_minutes(clean)
    return base_now + minutes * 60.0


def reschedule_queue_entry(
    workspace: Path,
    item_id: str,
    when_spec: str,
    *,
    cfg: dict | None = None,
    output: Path | None = None,
) -> str:
    """Update scheduled_epoch/scheduled_at for item_id and set status='pending'; returns new scheduled_at."""
    ws = _resolve_ws(workspace)
    tcfg = (cfg or {}).get("tiktok", {})
    new_epoch = round(parse_reschedule_spec(when_spec), 2)
    new_iso = datetime.fromtimestamp(new_epoch).strftime("%Y-%m-%d %H:%M:%S")

    def _resched(qd: dict) -> bool:
        for e in qd["schedule"]:
            if e.get("id") == item_id:
                e["scheduled_epoch"] = new_epoch
                e["scheduled_at"] = new_iso
                e["next_retry_epoch"] = 0.0
                if e.get("status") in ("failed", "cancelled", "pending"):
                    e["status"] = "pending"
                return True
        return False

    ok = bool(tiktok.mutate_queue(ws, _resched, output=output, tcfg=tcfg))
    if not ok:
        raise ValueError(f"Queue item {item_id!r} not found")
    return new_iso


# ----------------------------------------------------------------------------- Linux systemd --user setup
def systemd_user_dir() -> Path:
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg_cfg).expanduser() if xdg_cfg else (Path.home() / ".config")
    return base / "systemd" / "user"


def _systemctl_env() -> dict[str, str]:
    env = os.environ.copy()
    if "XDG_RUNTIME_DIR" not in env:
        runtime_candidate = Path(f"/run/user/{os.getuid()}")
        if runtime_candidate.is_dir():
            env["XDG_RUNTIME_DIR"] = str(runtime_candidate)
    if "DBUS_SESSION_BUS_ADDRESS" not in env and "XDG_RUNTIME_DIR" in env:
        bus_path = Path(env["XDG_RUNTIME_DIR"]) / "bus"
        if bus_path.exists():
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"
    return env


def _run_systemctl_user(*args: str, timeout: float = 8.0) -> tuple[int, str]:
    if shutil.which("systemctl") is None:
        return 127, "systemctl binary not found on this system"
    try:
        res = subprocess.run(
            ["systemctl", "--user", *args],
            env=_systemctl_env(),
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        out = (res.stdout + "\n" + res.stderr).strip()
        return res.returncode, out
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)


def build_systemd_units(project_root: Path | None = None, config_path: Path | None = None) -> tuple[str, str]:
    root = (project_root or PROJECT_ROOT).resolve()
    py_bin = root / "venv" / "bin" / "python"
    main_py = root / "main.py"
    cmd_parts = [shlex.quote(str(py_bin)), "-u", shlex.quote(str(main_py)), "--queue-tick"]
    if config_path is not None and config_path.resolve() != (root / "config.json").resolve():
        cmd_parts.extend(["--config", shlex.quote(str(config_path.resolve()))])
    exec_start = " ".join(cmd_parts)

    service_unit = (
        "[Unit]\n"
        "Description=Auto-Clipper TikTok Background Queue Worker\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"WorkingDirectory={root}\n"
        f"ExecStart={exec_start}\n"
        "Environment=PYTHONUNBUFFERED=1\n"
        "Nice=10\n"
    )
    timer_unit = (
        "[Unit]\n"
        "Description=Run Auto-Clipper TikTok Queue Check Every 3 Minutes\n\n"
        "[Timer]\n"
        "OnBootSec=2min\n"
        "OnUnitActiveSec=3min\n"
        "Persistent=true\n"
        "AccuracySec=15s\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return service_unit, timer_unit


def install_systemd_scheduler(
    project_root: Path | None = None,
    config_path: Path | None = None,
) -> tuple[bool, str]:
    """Write ~/.config/systemd/user/auto-clipper-scheduler.{service,timer} and enable the timer."""
    unit_dir = systemd_user_dir()
    service_path = unit_dir / SYSTEMD_SERVICE_NAME
    timer_path = unit_dir / SYSTEMD_TIMER_NAME
    service_txt, timer_txt = build_systemd_units(project_root=project_root, config_path=config_path)

    try:
        unit_dir.mkdir(parents=True, exist_ok=True)
        service_path.write_text(service_txt, encoding="utf-8")
        timer_path.write_text(timer_txt, encoding="utf-8")
    except OSError as exc:
        msg = (
            f"Could not write systemd user unit files to {unit_dir}/ ({exc}).\n"
            f"[scheduler] Run './venv/bin/python main.py --install-scheduler' in a normal user terminal."
        )
        print(f"[scheduler] {msg}")
        return False, msg
    print(f"[scheduler] wrote {service_path}")
    print(f"[scheduler] wrote {timer_path}")

    rc_reload, out_reload = _run_systemctl_user("daemon-reload")
    if rc_reload == 0:
        rc_enable, out_enable = _run_systemctl_user("enable", "--now", SYSTEMD_TIMER_NAME)
        if rc_enable == 0:
            msg = f"systemd user timer enabled and active ({SYSTEMD_TIMER_NAME})"
            print(f"[scheduler] {msg}")
            return True, msg
        err_detail = out_enable.splitlines()[0] if out_enable else f"exit code {rc_enable}"
    else:
        err_detail = out_reload.splitlines()[0] if out_reload else f"exit code {rc_reload}"

    manual_cmd = f"systemctl --user daemon-reload && systemctl --user enable --now {SYSTEMD_TIMER_NAME}"
    msg = (
        f"Unit files written to {unit_dir}/, but systemctl --user could not talk to user D-Bus ({err_detail}).\n"
        f"[scheduler] Run this non-sudo command in your desktop terminal to activate the timer:\n"
        f"            {manual_cmd}"
    )
    print(f"[scheduler] {msg}")
    return False, msg


def uninstall_systemd_scheduler() -> tuple[bool, str]:
    """Disable and remove ~/.config/systemd/user/auto-clipper-scheduler.{service,timer}."""
    unit_dir = systemd_user_dir()
    service_path = unit_dir / SYSTEMD_SERVICE_NAME
    timer_path = unit_dir / SYSTEMD_TIMER_NAME

    rc_dis, out_dis = _run_systemctl_user("disable", "--now", SYSTEMD_TIMER_NAME)
    removed_files = False
    for p in (timer_path, service_path):
        if p.exists():
            p.unlink(missing_ok=True)
            removed_files = True
            print(f"[scheduler] removed {p}")
    rc_rel, _ = _run_systemctl_user("daemon-reload")

    if rc_dis == 0 or rc_rel == 0:
        msg = f"Background scheduler disabled and removed ({SYSTEMD_TIMER_NAME})"
        print(f"[scheduler] {msg}")
        return True, msg
    if removed_files:
        err_line = out_dis.splitlines()[0] if out_dis else "user D-Bus unavailable"
        msg = (
            f"Removed unit files from {unit_dir}/ ({err_line}). "
            "If the timer is still loaded in systemd, run: systemctl --user daemon-reload"
        )
        print(f"[scheduler] {msg}")
        return True, msg

    msg = "Background scheduler was not installed"
    print(f"[scheduler] {msg}")
    return True, msg


def get_systemd_scheduler_status() -> dict:
    """Inspect whether auto-clipper-scheduler.timer is installed, enabled, and active."""
    unit_dir = systemd_user_dir()
    service_path = unit_dir / SYSTEMD_SERVICE_NAME
    timer_path = unit_dir / SYSTEMD_TIMER_NAME
    files_exist = service_path.is_file() and timer_path.is_file()

    rc_act, out_act = _run_systemctl_user("is-active", SYSTEMD_TIMER_NAME, timeout=3.0)
    rc_en, out_en = _run_systemctl_user("is-enabled", SYSTEMD_TIMER_NAME, timeout=3.0)
    active = rc_act == 0 and out_act.strip().splitlines()[-1].strip() == "active"
    enabled = rc_en == 0 and out_en.strip().splitlines()[-1].strip() in ("enabled", "static")

    if active:
        label = "Active (systemd)"
        detail = f"{SYSTEMD_TIMER_NAME} is running (checks queue every 3 min)"
    elif files_exist:
        label = "Installed (inactive)"
        detail = f"Unit files present in {unit_dir}; enable timer to start polling"
    else:
        label = "Inactive"
        detail = "Background systemd --user timer is not enabled"

    return {
        "installed": files_exist,
        "active": active,
        "enabled": enabled,
        "label": label,
        "detail": detail,
        "service_path": str(service_path),
        "timer_path": str(timer_path),
    }


# ----------------------------------------------------------------------------- safe batch media cache cleanup
def _heavy_files_in_batch_dir(bdir: Path) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    if not bdir.is_dir():
        return found
    for pat in HEAVY_BATCH_GLOBS:
        for candidate in sorted(bdir.glob(pat)):
            if candidate.name in PROTECTED_FILENAMES or candidate.is_dir():
                continue
            if candidate not in seen:
                seen.add(candidate)
                found.append(candidate)
    return found


def _file_disk_bytes(path: Path) -> int:
    if path.is_symlink():
        return 0
    try:
        return path.stat().st_size
    except OSError:
        return 0


def scan_batch_media_caches(workspace: Path) -> tuple[int, int]:
    """Return (batch_folders_with_media, total_reclaimable_bytes) across workspace/batch/*."""
    ws = _resolve_ws(workspace)
    batch_root = ws / "batch"
    folders = 0
    total_bytes = 0
    if batch_root.is_dir():
        for bdir in sorted(batch_root.iterdir()):
            if not bdir.is_dir():
                continue
            heavy = _heavy_files_in_batch_dir(bdir)
            if heavy:
                folders += 1
                total_bytes += sum(_file_disk_bytes(p) for p in heavy)
    for pat in ("temp_clip_*.mp4", "_tmp_cover_*.mp4"):
        for stray in ws.glob(pat):
            if stray.is_file() and stray.name not in PROTECTED_FILENAMES:
                total_bytes += _file_disk_bytes(stray)
    return folders, total_bytes


def _entry_matches_batch_dir(entry: dict, bdir_resolved: str, stem_prefix: str) -> bool:
    src = str(entry.get("source_batch_dir") or "").strip()
    if src:
        if src == bdir_resolved:
            return True
        try:
            if str(Path(src).expanduser().resolve()) == bdir_resolved:
                return True
        except OSError:
            pass
    if stem_prefix and str(entry.get("file") or "").startswith(f"{stem_prefix}_"):
        return True
    return False


def _is_batch_dir_completed(
    bdir: Path,
    schedule: list[dict],
    keep_batch_days: float,
    now: float,
    multi_schedule: list[dict] | None = None,
) -> bool:
    """True when zero active/failed items exist across ALL queues (TikTok, YouTube, Instagram)
    and either all queued platforms reached terminal published status or keep_batch_days has elapsed."""
    bdir_resolved = str(bdir.resolve())
    stem_prefix = ""
    meta_file = bdir / ".batch_meta.json"
    if meta_file.is_file():
        try:
            bmeta = json.loads(meta_file.read_text(encoding="utf-8"))
            stem_prefix = str(bmeta.get("stem_prefix") or "").strip("_")
        except (OSError, ValueError):
            pass

    combined: list[tuple[str, dict]] = []
    for e in schedule:
        if isinstance(e, dict) and _entry_matches_batch_dir(e, bdir_resolved, stem_prefix):
            plat = str(e.get("platform") or "tiktok").strip().lower()
            combined.append((plat, e))
    for e in multi_schedule or ():
        if isinstance(e, dict) and _entry_matches_batch_dir(e, bdir_resolved, stem_prefix):
            plat = str(e.get("platform") or "").strip().lower() or "multi"
            combined.append((plat, e))

    if any(str(e.get("status") or "") in UNRESOLVED_QUEUE_STATUSES for _, e in combined):
        return False

    if combined:
        clips_json = bdir / "clips.json"
        expected_count = 1
        if clips_json.is_file():
            try:
                raw_clips = json.loads(clips_json.read_text(encoding="utf-8"))
                if isinstance(raw_clips, list) and raw_clips:
                    expected_count = len(raw_clips)
            except (OSError, ValueError):
                pass

        by_platform: dict[str, list[dict]] = {}
        for plat, entry in combined:
            by_platform.setdefault(plat, []).append(entry)

        all_platforms_complete = True
        for plat_entries in by_platform.values():
            published_files = {
                str(e.get("file") or "")
                for e in plat_entries
                if str(e.get("status") or "") in ALL_TERMINAL_PUBLISHED_STATUSES
                and str(e.get("file") or "")
            }
            if len(published_files) < expected_count:
                all_platforms_complete = False
                break
        if all_platforms_complete:
            return True

    if keep_batch_days > 0:
        heavy = _heavy_files_in_batch_dir(bdir)
        if heavy:
            try:
                newest_mtime = max(p.lstat().st_mtime for p in heavy)
                if (now - newest_mtime) >= keep_batch_days * 86400.0:
                    return True
            except OSError:
                pass
    return False


def clean_batch_media_caches(
    workspace: Path,
    cfg: dict,
    *,
    output: Path | None = None,
    manual: bool = False,
) -> tuple[int, int, list[str]]:
    """Safely delete heavy media files (source.mp4, audio.wav, temp_clip_*.mp4) inside workspace/batch/<id>/.

    Preserves transcripts, clips.json, output/*, and all protected auth/queue/secret/profile files.
    Returns (cleaned_folder_count, freed_bytes, cleaned_folder_names).
    """
    ws = _resolve_ws(workspace)
    mcfg = cfg.get("maintenance", {})
    if not manual and not bool(mcfg.get("auto_clean_batch_cache", False)):
        return 0, 0, []

    keep_days = float(mcfg.get("keep_batch_days", 7))
    qdata = get_queue_snapshot(ws, cfg, output=output)
    tt_schedule: list[dict] = qdata.get("schedule", [])
    mp_data = publisher.get_multi_queue_snapshot(ws)
    mp_schedule: list[dict] = mp_data.get("schedule", [])
    now = time.time()

    batch_root = ws / "batch"
    cleaned_folders: list[str] = []
    freed_bytes = 0

    if batch_root.is_dir():
        for bdir in sorted(batch_root.iterdir()):
            if not bdir.is_dir():
                continue
            heavy = _heavy_files_in_batch_dir(bdir)
            if not heavy:
                continue
            if not manual and not _is_batch_dir_completed(
                bdir, tt_schedule, keep_days, now, multi_schedule=mp_schedule
            ):
                continue

            folder_freed = 0
            removed_any = False
            for media_file in heavy:
                if media_file.name in PROTECTED_FILENAMES:
                    continue
                sz = _file_disk_bytes(media_file)
                try:
                    media_file.unlink(missing_ok=True)
                    folder_freed += sz
                    removed_any = True
                except OSError:
                    pass
            if removed_any:
                cleaned_folders.append(bdir.name)
                freed_bytes += folder_freed

    if manual:
        for pat in ("temp_clip_*.mp4", "_tmp_cover_*.mp4"):
            for stray in sorted(ws.glob(pat)):
                if stray.name in PROTECTED_FILENAMES or stray.is_dir():
                    continue
                sz = _file_disk_bytes(stray)
                try:
                    stray.unlink(missing_ok=True)
                    freed_bytes += sz
                except OSError:
                    pass

    return len(cleaned_folders), freed_bytes, cleaned_folders


# ----------------------------------------------------------------------------- CLI status report
def print_queue_status(workspace: Path, cfg: dict, output: Path | None = None) -> None:
    ws = _resolve_ws(workspace)
    qdata = get_queue_snapshot(ws, cfg, output=output)
    history: dict = qdata.get("history", {})
    schedule: list[dict] = qdata.get("schedule", [])
    sys_info = get_systemd_scheduler_status()
    acc = tiktok.get_account_status(ws, cfg, verify_remote=False)
    cache_folders, cache_bytes = scan_batch_media_caches(ws)

    counts: dict[str, int] = {}
    for entry in schedule:
        st = str(entry.get("status") or "pending")
        counts[st] = counts.get(st, 0) + 1

    pub_cnt = sum(counts.get(k, 0) for k in tiktok.TERMINAL_PUBLISHED_STATUSES)
    pend_cnt = counts.get("pending", 0)
    up_cnt = counts.get("uploading", 0)
    fail_cnt = counts.get("failed", 0)

    acc_str = f"connected as {acc.label}" if acc else "not connected (--tiktok-connect)"
    auto_clean = bool(cfg.get("maintenance", {}).get("auto_clean_batch_cache", False))

    print(f"[scheduler] background timer : {sys_info['label']} — {sys_info['detail']}")
    print(f"[scheduler] TikTok account   : {acc_str}")
    print(f"[scheduler] queue file       : {tiktok.queue_path(ws)} (history={len(history)} published clip(s))")
    print(
        f"[scheduler] schedule summary : {pend_cnt} pending, {up_cnt} uploading, "
        f"{pub_cnt} published, {fail_cnt} failed"
    )
    print(
        f"[scheduler] batch media cache: {_format_bytes(cache_bytes)} across {cache_folders} batch folder(s) "
        f"(auto_clean_batch_cache={auto_clean})"
    )

    if not schedule:
        print("[scheduler] schedule is empty.")
        return

    print("\n  ID              STATUS               SCHEDULED AT         ATT  FILE / TITLE")
    print("  " + "-" * 86)
    for entry in schedule:
        eid = str(entry.get("id", ""))[:14]
        st = str(entry.get("status", "pending"))[:19]
        when = str(entry.get("scheduled_at", "n/a"))[:19]
        att = int(entry.get("attempts", 0))
        fname = str(entry.get("file", ""))
        title = str(entry.get("post_title", ""))
        print(f"  {eid:<14}  {st:<19}  {when:<19}  {att:>3}  {fname}")
        if title:
            print(f"  {'':<14}  {'':<19}  {'':<19}       Title: {title[:68]}")
        if entry.get("last_error"):
            print(f"  {'':<14}  {'':<19}  {'':<19}       Error: {str(entry['last_error'])[:68]}")
