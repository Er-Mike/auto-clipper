"""Offline smoke tests for core invariants and protected workspace contracts."""
from __future__ import annotations

import unittest

import clip_finder
import profiles
import scheduler
import web_api


class TestCoreContracts(unittest.TestCase):
    def test_parse_hms_variants(self) -> None:
        self.assertAlmostEqual(clip_finder.parse_hms(42), 42.0)
        self.assertAlmostEqual(clip_finder.parse_hms("90.5"), 90.5)
        self.assertAlmostEqual(clip_finder.parse_hms("01:30"), 90.0)
        self.assertAlmostEqual(clip_finder.parse_hms("00:01:30.19"), 90.19)
        self.assertAlmostEqual(clip_finder.parse_hms("01:02:03"), 3723.0)

    def test_profiles_bgr_rgb_roundtrip(self) -> None:
        self.assertEqual(profiles.bgr_to_rgb("00FFFF"), "#FFFF00")
        self.assertEqual(profiles.rgb_to_bgr("#FFFF00"), "00FFFF")
        for bgr in ("FFFFFF", "000000", "00FFFF", "123456", "A1B2C3"):
            with self.subTest(bgr=bgr):
                rgb = profiles.bgr_to_rgb(bgr)
                self.assertEqual(profiles.rgb_to_bgr(rgb), bgr)

    def test_protected_workspace_files_complete_and_unified(self) -> None:
        expected = {
            "tiktok_auth.json",
            "tiktok_queue.json",
            ".queue.lock",
            "youtube_auth.json",
            "instagram_auth.json",
            "buffer_auth.json",
            "publish_queue.json",
            ".publish_queue.lock",
            "oauth_secrets.json",
            "llm_keys.json",
            "creator_profiles.json",
            ".scheduler_tick.lock",
            "scheduler.log",
        }
        self.assertTrue(expected.issubset(scheduler.PROTECTED_FILENAMES))
        self.assertTrue(expected.issubset(web_api.PROTECTED_WORKSPACE_FILES))
        self.assertEqual(scheduler.PROTECTED_FILENAMES, web_api.PROTECTED_WORKSPACE_FILES)

    def test_whisper_model_options_include_multilingual_models(self) -> None:
        self.assertEqual(
            web_api.WHISPER_MODEL_OPTIONS,
            ["small.en", "small", "medium.en", "medium", "large-v3-turbo"],
        )


if __name__ == "__main__":
    unittest.main()
