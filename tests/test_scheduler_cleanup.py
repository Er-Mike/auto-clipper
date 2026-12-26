"""Offline regression tests for multi-platform batch cache cleanup in scheduler.py."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
import unittest

import publisher
import scheduler
import tiktok


def _make_batch_dir(ws: Path, name: str, stem_prefix: str) -> Path:
    bdir = ws / "batch" / name
    bdir.mkdir(parents=True, exist_ok=True)
    (bdir / ".batch_meta.json").write_text(
        json.dumps({"stem_prefix": stem_prefix}),
        encoding="utf-8",
    )
    (bdir / "clips.json").write_text(
        json.dumps([{"title": "viral_moment", "start": "00:00:05.00", "end": "00:00:35.00"}]),
        encoding="utf-8",
    )
    (bdir / "transcript.txt").write_text("[00:00:05 - 00:00:35] hello world\n", encoding="utf-8")
    (bdir / "source.mp4").write_bytes(b"0" * 4096)
    (bdir / "audio.wav").write_bytes(b"1" * 2048)
    (bdir / "temp_clip_1.mp4").write_bytes(b"2" * 1024)
    return bdir


def _write_queues(ws: Path, tt_schedule: list[dict], mp_schedule: list[dict]) -> None:
    (ws / tiktok.QUEUE_FILENAME).write_text(
        json.dumps({"history": {}, "schedule": tt_schedule, "last_uploaded_epoch": 0.0}),
        encoding="utf-8",
    )
    (ws / publisher.MULTI_QUEUE_FILENAME).write_text(
        json.dumps(
            {
                "history": {"youtube": {}, "instagram": {}},
                "schedule": mp_schedule,
                "last_uploaded_epoch": {"youtube": 0.0, "instagram": 0.0},
            }
        ),
        encoding="utf-8",
    )


class TestSchedulerMultiPlatformCleanup(unittest.TestCase):
    def test_does_not_clean_batch_while_youtube_pending_or_instagram_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            out = Path(tmp) / "output"
            ws.mkdir(parents=True)
            out.mkdir(parents=True)

            bdir_yt_pending = _make_batch_dir(ws, "01_yt_pending", "v01")
            bdir_ig_failed = _make_batch_dir(ws, "02_ig_failed", "v02")

            # Make heavy files older than keep_batch_days to verify active/failed multi-platform entries still block cleanup
            old_ts = time.time() - 30 * 86400
            for p in (*bdir_yt_pending.glob("source.*"), *bdir_ig_failed.glob("source.*")):
                os.utime(p, (old_ts, old_ts))
            for p in (bdir_yt_pending / "audio.wav", bdir_ig_failed / "audio.wav", bdir_yt_pending / "temp_clip_1.mp4", bdir_ig_failed / "temp_clip_1.mp4"):
                os.utime(p, (old_ts, old_ts))

            tt_schedule = [
                {
                    "id": "tt_1",
                    "file": "v01_01_viral_moment.mp4",
                    "status": "PUBLISH_COMPLETE",
                    "source_batch_dir": str(bdir_yt_pending.resolve()),
                },
                {
                    "id": "tt_2",
                    "file": "v02_01_viral_moment.mp4",
                    "status": "PUBLISH_COMPLETE",
                    "source_batch_dir": str(bdir_ig_failed.resolve()),
                },
            ]
            mp_schedule = [
                {
                    "id": "yt_1",
                    "platform": "youtube",
                    "file": "v01_01_viral_moment.mp4",
                    "status": "pending",
                    "source_batch_dir": str(bdir_yt_pending.resolve()),
                },
                {
                    "id": "ig_1",
                    "platform": "instagram",
                    "file": "v02_01_viral_moment.mp4",
                    "status": "failed",
                    "source_batch_dir": str(bdir_ig_failed.resolve()),
                },
            ]
            _write_queues(ws, tt_schedule, mp_schedule)

            cfg = {"maintenance": {"auto_clean_batch_cache": True, "keep_batch_days": 7}, "tiktok": {}}
            cleaned, freed, names = scheduler.clean_batch_media_caches(ws, cfg, output=out, manual=False)

            self.assertEqual(cleaned, 0)
            self.assertEqual(freed, 0)
            self.assertEqual(names, [])
            self.assertTrue((bdir_yt_pending / "source.mp4").exists())
            self.assertTrue((bdir_yt_pending / "audio.wav").exists())
            self.assertTrue((bdir_ig_failed / "source.mp4").exists())
            self.assertTrue((bdir_ig_failed / "audio.wav").exists())

    def test_cleans_only_heavy_media_when_all_platforms_finished_and_preserves_protected_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            out = Path(tmp) / "output"
            ws.mkdir(parents=True)
            out.mkdir(parents=True)

            bdir = _make_batch_dir(ws, "01_all_done", "v01")

            # Seed every protected workspace file to verify none are ever removed
            for fname in scheduler.PROTECTED_FILENAMES:
                p = ws / fname
                if not p.exists():
                    p.write_text("{}\n", encoding="utf-8")

            tt_schedule = [
                {
                    "id": "tt_done",
                    "file": "v01_01_viral_moment.mp4",
                    "status": "PUBLISH_COMPLETE",
                    "source_batch_dir": str(bdir.resolve()),
                }
            ]
            mp_schedule = [
                {
                    "id": "yt_done",
                    "platform": "youtube",
                    "file": "v01_01_viral_moment.mp4",
                    "status": "SCHEDULED_YOUTUBE",
                    "source_batch_dir": str(bdir.resolve()),
                },
                {
                    "id": "ig_done",
                    "platform": "instagram",
                    "file": "v01_01_viral_moment.mp4",
                    "status": "PUBLISHED_INSTAGRAM",
                    "source_batch_dir": str(bdir.resolve()),
                },
            ]
            _write_queues(ws, tt_schedule, mp_schedule)

            cfg = {"maintenance": {"auto_clean_batch_cache": True, "keep_batch_days": 7}, "tiktok": {}}
            cleaned, freed, names = scheduler.clean_batch_media_caches(ws, cfg, output=out, manual=False)

            self.assertEqual(cleaned, 1)
            self.assertEqual(names, ["01_all_done"])
            self.assertEqual(freed, 4096 + 2048 + 1024)

            # Heavy media deleted
            self.assertFalse((bdir / "source.mp4").exists())
            self.assertFalse((bdir / "audio.wav").exists())
            self.assertFalse((bdir / "temp_clip_1.mp4").exists())

            # Metadata & transcripts preserved
            self.assertTrue((bdir / "transcript.txt").exists())
            self.assertTrue((bdir / "clips.json").exists())

            # All protected root workspace files preserved
            for fname in scheduler.PROTECTED_FILENAMES:
                self.assertTrue((ws / fname).exists(), f"Protected file removed: {fname}")


if __name__ == "__main__":
    unittest.main()
