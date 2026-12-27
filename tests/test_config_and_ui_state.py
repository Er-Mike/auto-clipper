"""Offline unit tests for local config overlay (config_store.py) and UI state persistence."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from fastapi import HTTPException

import config_store
import main
import scheduler
import web_api


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sample_base_config(ws_value: str = "workspace", out_value: str = "output") -> dict:
    return {
        "paths": {"workspace": ws_value, "output": out_value},
        "download": {
            "cookies_from_browser": "",
            "cookies_file": "",
            "force_keyframes_at_cuts": False,
        },
        "whisper": {
            "model": "small.en",
            "language": "en",
            "beam_size": 5,
            "vad_min_silence_ms": 500,
        },
        "ollama": {
            "url": "http://localhost:11434/api/generate",
            "model": "qwen2.5:7b",
        },
        "llm": {
            "provider": "auto",
            "gemini_model": "gemini-2.5-flash",
            "groq_model": "llama-3.3-70b-versatile",
            "openai_base_url": "https://api.openai.com/v1",
            "openai_model": "gpt-4o-mini",
            "temperature": 0.3,
            "timeout_seconds": 60,
            "chunk_minutes": 20,
            "use_for_social_copy": True,
        },
        "clips": {
            "count_mode": "auto",
            "auto_min_score": 6.0,
            "auto_allow_zero": True,
            "min_seconds": 25,
            "max_seconds": 60,
            "max_clips": 8,
            "end_pad_seconds": 0.8,
        },
        "audio": {
            "normalize": True,
            "target_lufs": -14.0,
            "true_peak_db": -1.5,
            "lra": 11.0,
            "two_pass_loudnorm": True,
            "highpass_hz": 75,
            "cut_silences": False,
            "silence_threshold_db": -35.0,
            "min_silence_seconds": 0.65,
        },
        "cover": {
            "enabled": True,
            "attach_to_mp4": True,
            "jpeg_quality": 94,
            "font": "Montserrat Black",
            "max_words": 6,
            "max_lines": 3,
            "uppercase": True,
            "censor_profanity": False,
            "show_mood_badge": False,
        },
        "encode": {
            "prefer_nvenc": True,
            "nvenc_preset": "p4",
            "nvenc_cq": 23,
            "x264_preset": "veryfast",
            "x264_crf": 20,
            "audio_bitrate": "192k",
        },
        "reframe": {
            "split": {"preset": "cam_bottom_left", "top_ratio": 0.4},
        },
        "maintenance": {
            "auto_clean_batch_cache": True,
            "keep_batch_days": 7,
        },
        "tiktok": {
            "client_key": "",
            "client_secret": "",
            "redirect_uri": "http://127.0.0.1:8765/callback/",
            "post_mode": "direct",
            "privacy_level": "PUBLIC_TO_EVERYONE",
            "auto_fallback_self_only": True,
            "publish_interval_minutes": 180,
            "auto_post_after_render": False,
            "censor_profanity_in_caption": True,
            "max_hashtags": 7,
            "default_hashtags": ["fyp", "viral", "foryou", "clips"],
        },
        "youtube": {
            "client_id": "",
            "client_secret": "",
            "redirect_uri": "http://127.0.0.1:8766/callback/",
            "privacy_status": "public",
            "category_id": "24",
            "made_for_kids": False,
            "append_shorts_tag": True,
            "use_native_schedule": True,
            "publish_interval_minutes": 180,
        },
        "instagram": {
            "api_version": "v22.0",
            "share_to_feed": True,
            "hosting_mode": "none",
            "s3_endpoint": "",
            "s3_region": "auto",
            "s3_bucket": "",
            "public_base_url": "",
            "cleanup_after_publish": True,
            "publish_interval_minutes": 180,
        },
        "buffer": {
            "enabled": False,
            "api_url": "https://api.buffer.com",
            "upload_url": "https://uploads.buffer.com/uploads",
            "organization_id": "",
            "channel_id": "",
            "post_mode": "shareNow",
            "scheduling_type": "automatic",
            "include_hashtags": True,
            "thumbnail_offset_ms": 1000,
            "timeout_seconds": 180,
        },
    }


class TestConfigStore(unittest.TestCase):
    def test_resolve_root_workspace_steps_out_of_batch_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_rel = config_store.resolve_root_workspace({"paths": {"workspace": "workspace"}}, root)
            self.assertEqual(ws_rel, (root / "workspace").resolve())

            ws_batch = config_store.resolve_root_workspace(
                {"paths": {"workspace": "workspace/batch/yt_demo_1234"}},
                root,
            )
            self.assertEqual(ws_batch, (root / "workspace").resolve())

            abs_batch = root / "custom_ws" / "batch" / "local_slot"
            ws_abs_batch = config_store.resolve_root_workspace(
                {"paths": {"workspace": str(abs_batch)}},
                root,
            )
            self.assertEqual(ws_abs_batch, (root / "custom_ws").resolve())

    def test_deep_merge_and_compute_overrides_minimal_diff(self) -> None:
        base = {
            "whisper": {"model": "small.en", "language": "en"},
            "clips": {"auto_min_score": 6.0, "max_clips": 8},
            "audio": {"normalize": True},
            "tiktok": {"default_hashtags": ["fyp", "viral"]},
        }
        override = {
            "whisper": {"model": "medium.en"},
            "tiktok": {"default_hashtags": ["gaming", "clips"]},
        }
        merged = config_store.deep_merge(base, override)
        self.assertEqual(base["whisper"]["model"], "small.en")  # base untouched
        self.assertEqual(merged["whisper"], {"model": "medium.en", "language": "en"})
        self.assertEqual(merged["tiktok"]["default_hashtags"], ["gaming", "clips"])

        diff = config_store.compute_overrides(base, merged)
        self.assertEqual(
            diff,
            {
                "whisper": {"model": "medium.en"},
                "tiktok": {"default_hashtags": ["gaming", "clips"]},
            },
        )

        # JSON numeric equivalence (6 == 6.0) should not emit override, while bool vs int should
        numeric_same = config_store.deep_merge(base, {"clips": {"auto_min_score": 6}})
        self.assertEqual(config_store.compute_overrides(base, numeric_same), {})
        bool_vs_int = config_store.deep_merge(base, {"audio": {"normalize": 1}})
        self.assertEqual(config_store.compute_overrides(base, bool_vs_int), {"audio": {"normalize": 1}})

    def test_save_minimal_diff_corrupt_fallback_secret_stripping_and_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.json"
            base = _sample_base_config()
            cfg_path.write_text(json.dumps(base, indent=2) + "\n", encoding="utf-8")
            base_hash = _sha256(cfg_path)
            local_path = root / "workspace" / config_store.LOCAL_CONFIG_FILENAME

            # Missing config.local.json -> factory defaults
            self.assertEqual(config_store.load_effective_config(cfg_path), base)

            # Save a patch with one override, one unchanged default, and forbidden secret keys
            eff = config_store.save_local_config_patch(
                cfg_path,
                {
                    "whisper": {"model": "large-v3-turbo", "language": "en"},
                    "tiktok": {"client_key": "leaked_key", "client_secret": "leaked_secret"},
                    "buffer": {"api_key": "leaked_buf"},
                },
            )
            self.assertEqual(eff["whisper"]["model"], "large-v3-turbo")
            self.assertEqual(eff["tiktok"]["client_key"], "")
            self.assertEqual(eff["tiktok"]["client_secret"], "")
            self.assertNotIn("api_key", eff["buffer"])

            # config.json untouched byte-for-byte
            self.assertEqual(_sha256(cfg_path), base_hash)

            # Minimal diff only in workspace/config.local.json
            saved_local = json.loads(local_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_local, {"whisper": {"model": "large-v3-turbo"}})

            # Reverting to factory default drops config.local.json completely
            reverted = config_store.save_local_config_patch(cfg_path, {"whisper": {"model": "small.en"}})
            self.assertEqual(reverted["whisper"]["model"], "small.en")
            self.assertFalse(local_path.exists())
            self.assertEqual(_sha256(cfg_path), base_hash)

            # Corrupt JSON falls back cleanly without crashing
            local_path.parent.mkdir(parents=True, exist_ok=True)
            local_path.write_text("{corrupt json!!!", encoding="utf-8")
            with mock.patch("sys.stderr", new=io.StringIO()):
                fallback = config_store.load_effective_config(cfg_path)
            self.assertEqual(fallback, base)

            # Non-dict JSON falls back cleanly without crashing
            local_path.write_text('["not", "an", "object"]', encoding="utf-8")
            with mock.patch("sys.stderr", new=io.StringIO()):
                fallback2 = config_store.load_effective_config(cfg_path)
            self.assertEqual(fallback2, base)

            # Save valid override, then reset_local_config deletes it
            config_store.save_local_config_patch(cfg_path, {"clips": {"max_clips": 12}})
            self.assertTrue(local_path.exists())
            after_reset = config_store.reset_local_config(cfg_path)
            self.assertFalse(local_path.exists())
            self.assertEqual(after_reset["clips"]["max_clips"], 8)
            self.assertEqual(_sha256(cfg_path), base_hash)

    def test_main_cli_reads_effective_config_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.json"
            base = _sample_base_config()
            cfg_path.write_text(json.dumps(base, indent=2) + "\n", encoding="utf-8")
            base_hash = _sha256(cfg_path)

            config_store.save_local_config_patch(
                cfg_path,
                {"buffer": {"enabled": True, "organization_id": "org_local_42", "channel_id": "ch_local_99"}},
            )

            parser = main.build_parser()
            args = parser.parse_args(["--buffer-status", "--config", str(cfg_path)])
            buf_out = io.StringIO()
            with mock.patch("sys.stdout", new=buf_out):
                rc = main.run(args, parser)

            self.assertEqual(rc, 0)
            output = buf_out.getvalue()
            self.assertIn("org_local_42", output)
            self.assertIn("ch_local_99", output)
            self.assertIn("enabled         : True", output)
            self.assertEqual(_sha256(cfg_path), base_hash)


class TestWebApiConfigOverlayAndUiState(unittest.TestCase):
    def test_all_web_api_settings_endpoints_never_mutate_config_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "workspace"
            out = root / "output"
            ws.mkdir(parents=True)
            out.mkdir(parents=True)
            cfg_path = root / "config.json"
            base = _sample_base_config()
            cfg_path.write_text(json.dumps(base, indent=2) + "\n", encoding="utf-8")
            before_hash = _sha256(cfg_path)

            # Seed protected secret/state files to verify reset never removes them
            (ws / "creator_profiles.json").write_text('{"active_slug": "", "profiles": []}\n', encoding="utf-8")
            (ws / "tiktok_queue.json").write_text('{"history": {}, "schedule": []}\n', encoding="utf-8")
            (ws / "publish_queue.json").write_text('{"history": {}, "schedule": []}\n', encoding="utf-8")

            with mock.patch.object(web_api, "CONFIG_PATH", cfg_path):
                web_api.api_config_whisper(web_api.WhisperConfigRequest(model="medium.en"))
                web_api.api_config_pipeline(
                    web_api.PipelineConfigRequest(
                        clips={"max_clips": 12, "min_seconds": 20},
                        audio={"target_lufs": -16.0, "cut_silences": True},
                        download={"cookies_from_browser": "firefox"},
                    )
                )
                web_api.api_config_llm(
                    web_api.LLMConfigRequest(
                        provider="groq",
                        groq_model="llama-3.3-70b-versatile",
                        temperature=0.5,
                        keys={"groq": "gsk_test_secret_123456"},
                    )
                )
                web_api.api_publish_maintenance(web_api.MaintenanceRequest(auto_clean_batch_cache=False))
                web_api.api_save_tiktok_config(
                    web_api.TikTokConfigRequest(
                        client_key="tt_key_secret_9999",
                        client_secret="tt_sec_secret_8888",
                        post_mode="inbox",
                        privacy_level="SELF_ONLY",
                        default_hashtags="fyp gaming",
                    )
                )
                web_api.api_save_youtube_config(
                    web_api.YouTubeConfigRequest(
                        client_id="yt_id_secret_7777",
                        client_secret="yt_sec_secret_6666",
                        privacy_status="unlisted",
                        category_id="20",
                        publish_interval_minutes=240,
                    )
                )
                web_api.api_save_instagram_config(
                    web_api.InstagramConfigRequest(
                        hosting_mode="public_url",
                        public_base_url="https://cdn.example.com",
                        ig_user_id="17841400000",
                        access_token="ig_tok_secret_5555",
                    )
                )
                web_api.api_save_buffer_config(
                    web_api.BufferConfigRequest(
                        api_key="buf_key_secret_4444",
                        enabled=True,
                        organization_id="org_1",
                        channel_id="ch_1",
                        post_mode="addToQueue",
                    )
                )

                # config.json MUST be byte-for-byte unchanged
                self.assertEqual(_sha256(cfg_path), before_hash)

                # All overrides live in workspace/config.local.json and contain zero secrets
                local_path = ws / config_store.LOCAL_CONFIG_FILENAME
                self.assertTrue(local_path.is_file())
                local_raw = local_path.read_text(encoding="utf-8")
                for secret in (
                    "gsk_test_secret_123456",
                    "tt_key_secret_9999",
                    "tt_sec_secret_8888",
                    "yt_id_secret_7777",
                    "yt_sec_secret_6666",
                    "ig_tok_secret_5555",
                    "buf_key_secret_4444",
                ):
                    self.assertNotIn(secret, local_raw)

                local_data = json.loads(local_raw)
                self.assertEqual(local_data["whisper"]["model"], "medium.en")
                self.assertEqual(local_data["clips"]["max_clips"], 12)
                self.assertEqual(local_data["audio"]["target_lufs"], -16.0)
                self.assertEqual(local_data["download"]["cookies_from_browser"], "firefox")
                self.assertEqual(local_data["llm"]["provider"], "groq")
                self.assertEqual(local_data["maintenance"]["auto_clean_batch_cache"], False)
                self.assertEqual(local_data["tiktok"]["post_mode"], "inbox")
                self.assertEqual(local_data["youtube"]["privacy_status"], "unlisted")
                self.assertEqual(local_data["instagram"]["hosting_mode"], "public_url")
                self.assertEqual(local_data["buffer"]["channel_id"], "ch_1")

                # Effective GET /api/config reflects merged overrides
                snap = web_api.api_get_config()["config"]
                self.assertEqual(snap["whisper"]["model"], "medium.en")
                self.assertEqual(snap["clips"]["max_clips"], 12)
                self.assertEqual(snap["tiktok"]["post_mode"], "inbox")

                # DELETE /api/config/local restores factory defaults without touching secrets/queues/profiles
                reset_res = web_api.api_reset_local_config()
                self.assertTrue(reset_res["ok"])
                self.assertFalse(local_path.exists())
                self.assertEqual(reset_res["config"]["whisper"]["model"], "small.en")
                self.assertEqual(reset_res["config"]["clips"]["max_clips"], 8)
                self.assertEqual(_sha256(cfg_path), before_hash)

                for preserved in (
                    "oauth_secrets.json",
                    "llm_keys.json",
                    "instagram_auth.json",
                    "buffer_auth.json",
                    "creator_profiles.json",
                    "tiktok_queue.json",
                    "publish_queue.json",
                ):
                    self.assertTrue((ws / preserved).is_file(), f"Expected protected file to remain: {preserved}")

    def test_ui_state_endpoints_atomic_whitelist_corrupt_fallback_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "workspace"
            ws.mkdir(parents=True)
            cfg_path = root / "config.json"
            cfg_path.write_text(json.dumps(_sample_base_config(), indent=2) + "\n", encoding="utf-8")
            ui_path = ws / web_api.UI_STATE_FILENAME

            with mock.patch.object(web_api, "CONFIG_PATH", cfg_path):
                # Missing file -> {}
                self.assertEqual(web_api.api_get_ui_state(), {})

                # PUT stores whitelisted keys and strips transient/secret/unknown keys
                put_res = web_api.api_put_ui_state(
                    {
                        "active_view": "publish",
                        "publish_tab": "buffer",
                        "settings_tab": "defaults",
                        "theme": "dark",
                        "advanced_open": True,
                        "console_open": False,
                        "layout": "split",
                        "split_preset": "cam_top_right",
                        "mode": "hybrid",
                        "max_clips": 10,
                        "min_score": 7.5,
                        "lang": "it",
                        "whisper_model": "medium.en",
                        "profile": "creator_one",
                        "normalize_audio": False,
                        "cut_silences": True,
                        "platforms": ["tiktok", "buffer", "invalid_plat", "buffer"],
                        # Must be ignored:
                        "sources": ["https://youtube.com/watch?v=abc"],
                        "only": "1,3",
                        "time_range": "00:01:00-00:05:00",
                        "force": True,
                        "api_key": "super_secret_key",
                        "client_secret": "super_secret_oauth",
                        "unknown_field": "drop_me",
                    }
                )
                self.assertTrue(put_res["ok"])
                saved = put_res["state"]
                self.assertEqual(saved["active_view"], "publish")
                self.assertEqual(saved["publish_tab"], "buffer")
                self.assertEqual(saved["theme"], "dark")
                self.assertEqual(saved["layout"], "split")
                self.assertEqual(saved["platforms"], ["tiktok", "buffer"])
                for forbidden in ("sources", "only", "time_range", "force", "api_key", "client_secret", "unknown_field"):
                    self.assertNotIn(forbidden, saved)

                self.assertTrue(ui_path.is_file())
                self.assertEqual(web_api.api_get_ui_state(), saved)

                # Non-object payload -> 400
                with self.assertRaises(HTTPException) as ctx_400:
                    web_api.api_put_ui_state(["bad"])
                self.assertEqual(ctx_400.exception.status_code, 400)

                # Oversized payload -> 413
                with self.assertRaises(HTTPException) as ctx_413:
                    web_api.api_put_ui_state({"profile": "x" * 20_000})
                self.assertEqual(ctx_413.exception.status_code, 413)

                # Corrupt JSON -> {} cleanly (never 500)
                ui_path.write_text("{not valid json", encoding="utf-8")
                self.assertEqual(web_api.api_get_ui_state(), {})

                # DELETE removes ui_state.json
                del_res = web_api.api_delete_ui_state()
                self.assertEqual(del_res, {"ok": True})
                self.assertFalse(ui_path.exists())
                # Second delete is idempotent
                self.assertEqual(web_api.api_delete_ui_state(), {"ok": True})

    def test_config_local_and_ui_state_survive_clear_cache_and_scheduler_cleanup(self) -> None:
        self.assertIn("config.local.json", scheduler.PROTECTED_FILENAMES)
        self.assertIn("ui_state.json", scheduler.PROTECTED_FILENAMES)
        self.assertIn("config.local.json", web_api.PROTECTED_WORKSPACE_FILES)
        self.assertIn("ui_state.json", web_api.PROTECTED_WORKSPACE_FILES)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            out = Path(tmp) / "output"
            ws.mkdir(parents=True)
            out.mkdir(parents=True)

            local_cfg = ws / config_store.LOCAL_CONFIG_FILENAME
            ui_state = ws / web_api.UI_STATE_FILENAME
            local_cfg.write_text('{"whisper": {"model": "medium.en"}}\n', encoding="utf-8")
            ui_state.write_text('{"active_view": "clips", "theme": "dark"}\n', encoding="utf-8")

            # Add disposable workspace media & temp files
            (ws / "source.mp4").write_bytes(b"video" * 100)
            (ws / "audio.wav").write_bytes(b"audio" * 100)
            (ws / "temp_clip_1.mp4").write_bytes(b"tmp" * 100)
            bdir = ws / "batch" / "01_slot"
            bdir.mkdir(parents=True)
            (bdir / "source.mp4").write_bytes(b"batch" * 100)

            protected = web_api._protected_workspace_paths(ws)
            self.assertIn(local_cfg.resolve(), protected)
            self.assertIn(ui_state.resolve(), protected)

            # Clear Cache must skip config.local.json and ui_state.json while removing disposable files
            entries, _ = web_api._scan_workspace_cache(ws)
            entry_names = {e["name"] for e in entries}
            self.assertNotIn("config.local.json", entry_names)
            self.assertNotIn("ui_state.json", entry_names)

            removed, freed, errors = web_api._clear_workspace_cache(ws)
            self.assertGreater(removed, 0)
            self.assertGreater(freed, 0)
            self.assertEqual(errors, [])
            self.assertFalse((ws / "source.mp4").exists())
            self.assertFalse((ws / "audio.wav").exists())
            self.assertTrue(local_cfg.is_file())
            self.assertTrue(ui_state.is_file())

            # Scheduler manual cleanup also preserves them
            (ws / "temp_clip_2.mp4").write_bytes(b"tmp2" * 50)
            scheduler.clean_batch_media_caches(ws, {"maintenance": {}}, output=out, manual=True)
            self.assertFalse((ws / "temp_clip_2.mp4").exists())
            self.assertTrue(local_cfg.is_file())
            self.assertTrue(ui_state.is_file())


if __name__ == "__main__":
    unittest.main()
