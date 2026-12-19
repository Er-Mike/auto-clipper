"""Offline unit tests for Whisper English-only -> multilingual auto-resolution."""
from __future__ import annotations

import unittest

import transcriber


class TestTranscriberLanguageModel(unittest.TestCase):
    def test_italian_auto_switches_english_only_models(self) -> None:
        self.assertEqual(transcriber.resolve_whisper_model("small.en", "it"), ("small", True))
        self.assertEqual(transcriber.resolve_whisper_model("medium.en", "it"), ("medium", True))
        self.assertEqual(transcriber.resolve_whisper_model("base.en", "IT"), ("base", True))
        self.assertEqual(transcriber.resolve_whisper_model("tiny.en", "es"), ("tiny", True))

    def test_english_keeps_english_only_models(self) -> None:
        self.assertEqual(transcriber.resolve_whisper_model("small.en", "en"), ("small.en", False))
        self.assertEqual(transcriber.resolve_whisper_model("small.en", "EN"), ("small.en", False))
        self.assertEqual(transcriber.resolve_whisper_model("small.en", "english"), ("small.en", False))
        self.assertEqual(transcriber.resolve_whisper_model("small.en", ""), ("small.en", False))

    def test_multilingual_models_stay_unchanged(self) -> None:
        self.assertEqual(
            transcriber.resolve_whisper_model("large-v3-turbo", "it"),
            ("large-v3-turbo", False),
        )
        self.assertEqual(transcriber.resolve_whisper_model("small", "it"), ("small", False))
        self.assertEqual(transcriber.resolve_whisper_model("medium", "en"), ("medium", False))


if __name__ == "__main__":
    unittest.main()
