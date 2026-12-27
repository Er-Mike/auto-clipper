"""Offline unit tests for downloader.py (time range parsing, yt-dlp options, bot-gate hint)."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock

import yt_dlp

import downloader


class TestDownloaderHelpers(unittest.TestCase):
    def test_parse_time_range_valid_formats(self) -> None:
        self.assertEqual(downloader.parse_time_range("00:10:00-00:40:00"), (600.0, 2400.0))
        self.assertEqual(downloader.parse_time_range("5:30-12:00"), (330.0, 720.0))
        self.assertEqual(downloader.parse_time_range("10-90"), (10.0, 90.0))
        self.assertEqual(downloader.parse_time_range(" 00:01:15.5 - 00:02:30.25 "), (75.5, 150.25))

    def test_parse_time_range_invalid_and_reversed_raise(self) -> None:
        bad_inputs = [
            "",
            "   ",
            "100-50",
            "60-60",
            "-10-20",
            "00:10:00-00:05:00",
            "10",
            "10-20-30",
            "abc-def",
            "01:75-02:00",
            "00:65:00-01:00:00",
        ]
        for spec in bad_inputs:
            with self.subTest(spec=spec):
                with self.assertRaises(ValueError):
                    downloader.parse_time_range(spec)

    def test_build_ydl_opts_cookies_and_time_range(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            ws.mkdir(parents=True)

            # Browser cookies only
            opts_browser = downloader.build_ydl_opts(ws, cookies_from_browser="Chrome")
            self.assertFalse(opts_browser.get("no_warnings"))
            self.assertEqual(
                opts_browser.get("extractor_args"),
                {"youtube": {"player_client": ["default", "-visionos"]}},
            )
            self.assertEqual(opts_browser.get("cookiesfrombrowser"), ("chrome",))
            self.assertNotIn("cookiefile", opts_browser)
            self.assertNotIn("download_ranges", opts_browser)

            # Existing cookies_file takes precedence over cookies_from_browser
            cfile = Path(tmp) / "cookies.txt"
            cfile.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            opts_file = downloader.build_ydl_opts(
                ws,
                cookies_from_browser="firefox",
                cookies_file=cfile,
                time_range=(60.0, 180.0),
                force_keyframes_at_cuts=True,
            )
            self.assertEqual(opts_file.get("cookiefile"), str(cfile))
            self.assertNotIn("cookiesfrombrowser", opts_file)
            self.assertTrue(callable(opts_file.get("download_ranges")))
            self.assertTrue(opts_file.get("force_keyframes_at_cuts"))

            ranges = list(opts_file["download_ranges"]({}, None))
            self.assertEqual(ranges, [{"start_time": 60.0, "end_time": 180.0}])

            # Non-existent cookies_file falls back to cookies_from_browser
            opts_fallback = downloader.build_ydl_opts(
                ws,
                cookies_from_browser="brave",
                cookies_file=Path(tmp) / "missing_cookies.txt",
            )
            self.assertNotIn("cookiefile", opts_fallback)
            self.assertEqual(opts_fallback.get("cookiesfrombrowser"), ("brave",))

    def test_youtube_bot_gate_raises_actionable_cookie_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            ws.mkdir(parents=True)

            class _FakeYDL:
                def __init__(self, _opts):
                    pass

                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return False

                def download(self, _urls):
                    raise yt_dlp.utils.DownloadError(
                        "ERROR: [youtube] Sign in to confirm you're not a bot."
                    )

            with mock.patch.object(downloader.yt_dlp, "YoutubeDL", _FakeYDL):
                with self.assertRaises(RuntimeError) as ctx:
                    downloader.download_video("https://www.youtube.com/watch?v=dQw4w9WgXcQ", ws)
            self.assertIn("--cookies-from-browser", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
