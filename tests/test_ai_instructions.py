"""Offline unit tests for Custom AI Clip Instructions & Min Face Duration (EN/IT)."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from fastapi import HTTPException

import clip_constraints
import clip_finder
import llm_client
import main
import web_api


def _sample_clips_cfg() -> dict:
    return {
        "count_mode": "auto",
        "auto_min_score": 6.0,
        "auto_allow_zero": True,
        "min_seconds": 25,
        "max_seconds": 60,
        "max_clips": 8,
        "dedupe_overlap_ratio": 0.5,
        "end_pad_seconds": 0.8,
        "chunk_overlap_seconds": 45,
        "per_chunk_min": 3,
        "per_chunk_max": 6,
        "ai_instructions": "",
        "min_face_seconds": 0.0,
    }


def _sample_cfg() -> dict:
    return {
        "paths": {"workspace": "workspace", "output": "output"},
        "whisper": {"model": "small.en", "language": "en"},
        "clips": _sample_clips_cfg(),
        "auto": {},
        "ollama": {"url": "http://localhost:11434/api/generate", "model": "qwen2.5:7b"},
        "llm": {"provider": "auto", "use_for_social_copy": False},
        "tiktok": {
            "client_key": "",
            "client_secret": "",
            "redirect_uri": "http://127.0.0.1:8765/callback/",
            "default_hashtags": ["fyp", "viral", "foryou", "clips"],
        },
        "reframe": {
            "smart_face": {"detect_width": 640, "min_confidence": 0.5, "model_selection": 1},
            "smart_split": {
                "fullscreen_face_height": 0.22,
                "center_zone": [0.38, 0.62],
                "center_min_face_height": 0.08,
                "corner_region": {"w": 0.38, "h": 0.62},
                "auto_corner_scan": True,
            },
        },
    }


class TestPromptAndHybridInjection(unittest.TestCase):
    def test_build_prompt_includes_and_omits_custom_instructions(self) -> None:
        chunk = [(0.0, 12.0, "Here comes the boss fight!"), (12.0, 35.0, "No way we actually beat it!")]
        ccfg = _sample_clips_cfg()

        plain = clip_finder.build_prompt(chunk, 1, 1, ccfg, count_mode="auto")
        self.assertNotIn("USER CUSTOM INSTRUCTIONS", plain)

        blank = clip_finder.build_prompt(chunk, 1, 1, ccfg, count_mode="auto", ai_instructions="   \n  ")
        self.assertEqual(plain, blank)

        rule = "La clip deve contenere momenti in cui succede un boss fight"
        guided_auto = clip_finder.build_prompt(chunk, 1, 1, ccfg, count_mode="auto", ai_instructions=rule)
        self.assertIn("USER CUSTOM INSTRUCTIONS (HIGHEST PRIORITY)", guided_auto)
        self.assertIn("Italian or English", guided_auto)
        self.assertIn(rule, guided_auto)
        self.assertLess(guided_auto.index("USER CUSTOM INSTRUCTIONS (HIGHEST PRIORITY)"), guided_auto.index("\nTASK\n"))
        self.assertIn("returning 0 clips is better", guided_auto)

        guided_fixed = clip_finder.build_prompt(chunk, 1, 1, ccfg, count_mode="fixed", ai_instructions=rule)
        self.assertIn("USER CUSTOM INSTRUCTIONS (HIGHEST PRIORITY)", guided_fixed)
        self.assertIn("fixed target count", guided_fixed)

    def test_hybrid_refine_injects_instructions_and_updates_score(self) -> None:
        cfg = _sample_cfg()
        segs = [(0.0, 35.0, "The dragon boss fight just started and we clutched it!")]
        clips = [
            {
                "title": "initial_clip",
                "start": "00:00:00.00",
                "end": "00:00:35.00",
                "hook": "Initial hook",
                "score": 6.5,
            }
        ]
        captured_prompts: list[str] = []
        fake_resolved = llm_client.ResolvedLLM(provider="gemini", model="gemini-2.5-flash")

        def _fake_generate(_cfg, _ws, prompt, **_kwargs):
            captured_prompts.append(prompt)
            return json.dumps({
                "title": "dragon_boss_clutch",
                "hook": "Clutching the dragon boss fight",
                "cover": "DRAGON BOSS CLUTCH",
                "post_title": "Insane clutch during the dragon boss fight",
                "description": "Watch this last-second boss fight win. Would you have survived?",
                "hashtags": ["#bossfight", "#dragon", "#clutch", "#gaming", "#fyp"],
                "score": 9,
            })

        with (
            mock.patch.object(llm_client, "resolve_provider", return_value=fake_resolved),
            mock.patch.object(llm_client, "generate_json", side_effect=_fake_generate),
        ):
            updated = clip_finder.refine_with_llm(
                clips,
                segs,
                None,
                cfg,
                ai_instructions="Scegli solo clip con boss fight",
                count_mode="auto",
            )

        self.assertEqual(updated, 1)
        self.assertEqual(len(captured_prompts), 1)
        self.assertIn("USER CUSTOM INSTRUCTIONS (HIGHEST PRIORITY)", captured_prompts[0])
        self.assertIn("Italian or English", captured_prompts[0])
        self.assertIn("Scegli solo clip con boss fight", captured_prompts[0])
        self.assertEqual(clips[0]["score"], 9.0)


class TestCacheInvalidation(unittest.TestCase):
    def test_clips_need_refresh_detects_ai_instructions_and_min_face_changes(self) -> None:
        cfg = _sample_cfg()
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            transcript = ws / "transcript.txt"
            clips_path = ws / "clips.json"
            transcript.write_text("[00:00:00 - 00:00:30] Hello world\n", encoding="utf-8")
            clips_path.write_text(
                json.dumps([{"title": "hello", "start": "00:00:00", "end": "00:00:30", "hook": "Hi", "score": 8.0}]),
                encoding="utf-8",
            )

            # Meta written with empty instructions and min_face_seconds=0
            clip_finder._write_clips_meta(
                ws, clips_path, transcript, "llm", 8, cfg["clips"], 1,
                count_mode="auto", min_score=6.0, ai_instructions="", min_face_seconds=0.0,
            )
            meta_saved = clip_finder._read_clips_meta(ws)
            self.assertIsNotNone(meta_saved)
            assert meta_saved is not None
            self.assertEqual(meta_saved["ai_instructions"], "")
            self.assertEqual(meta_saved["min_face_seconds"], 0.0)

            self.assertFalse(
                clip_finder.clips_need_refresh(
                    ws, cfg, "llm", 8, count_mode="auto", min_score=6.0, ai_instructions="", min_face_seconds=0.0
                )
            )
            self.assertTrue(
                clip_finder.clips_need_refresh(
                    ws, cfg, "llm", 8, count_mode="auto", min_score=6.0, ai_instructions="Include boss fights"
                )
            )
            self.assertTrue(
                clip_finder.clips_need_refresh(
                    ws, cfg, "llm", 8, count_mode="auto", min_score=6.0, ai_instructions="", min_face_seconds=5.0
                )
            )

            # Meta written with instruction A + explicit min_face_seconds=4.0
            clip_finder._write_clips_meta(
                ws, clips_path, transcript, "llm", 8, cfg["clips"], 1,
                count_mode="auto", min_score=6.0, ai_instructions="Include boss fights", min_face_seconds=4.0,
            )
            self.assertFalse(
                clip_finder.clips_need_refresh(
                    ws, cfg, "llm", 8, count_mode="auto", min_score=6.0,
                    ai_instructions="  Include   boss fights \n", min_face_seconds=4.0,
                )
            )
            self.assertTrue(
                clip_finder.clips_need_refresh(
                    ws, cfg, "llm", 8, count_mode="auto", min_score=6.0,
                    ai_instructions="Include boss fights", min_face_seconds=5.0,
                )
            )
            self.assertTrue(
                clip_finder.clips_need_refresh(
                    ws, cfg, "llm", 8, count_mode="auto", min_score=6.0,
                    ai_instructions="Include funny fails", min_face_seconds=4.0,
                )
            )
            self.assertTrue(
                clip_finder.clips_need_refresh(
                    ws, cfg, "llm", 8, count_mode="auto", min_score=6.0, ai_instructions="", min_face_seconds=0.0
                )
            )

            # Backward compatibility: legacy meta without ai_instructions / min_face_seconds keys
            meta_path = ws / clip_finder.CLIPS_META
            legacy = json.loads(meta_path.read_text(encoding="utf-8"))
            legacy.pop("ai_instructions", None)
            legacy.pop("ai_instructions_hash", None)
            legacy.pop("min_face_seconds", None)
            meta_path.write_text(json.dumps(legacy), encoding="utf-8")
            self.assertFalse(
                clip_finder.clips_need_refresh(
                    ws, cfg, "llm", 8, count_mode="auto", min_score=6.0, ai_instructions="", min_face_seconds=0.0
                )
            )
            self.assertTrue(
                clip_finder.clips_need_refresh(
                    ws, cfg, "llm", 8, count_mode="auto", min_score=6.0, ai_instructions="", min_face_seconds=3.5
                )
            )


class TestFaceDurationParserAndVisualCheck(unittest.TestCase):
    def test_parse_min_face_seconds_bilingual_spec_cases(self) -> None:
        self.assertAlmostEqual(
            clip_constraints.parse_min_face_seconds("nelle clip si deve vedere per almeno 5 secondi la faccia di tizio"),
            5.0,
        )
        self.assertAlmostEqual(
            clip_constraints.parse_min_face_seconds("volto visibile per 3,5 sec"),
            3.5,
        )
        self.assertAlmostEqual(
            clip_constraints.parse_min_face_seconds("volto visibile 3,5 sec"),
            3.5,
        )
        self.assertAlmostEqual(
            clip_constraints.parse_min_face_seconds("face visible for at least 5 seconds"),
            5.0,
        )
        self.assertAlmostEqual(
            clip_constraints.parse_min_face_seconds("clips must contain moments where X happens"),
            0.0,
        )

    def test_parse_face_duration_variants_and_effective_max(self) -> None:
        cases = [
            ("The streamer's face must be visible for at least 5 seconds", 5.0, False),
            ("Show a face for at least 5 seconds", 5.0, False),
            ("at least 5s of face", 5.0, False),
            ("face visible for at least 5.5 sec", 5.5, False),
            ("face >= 5s", 5.0, False),
            ("on camera for at least 4 seconds", 4.0, False),
            ("in camera per almeno 6 secondi", 6.0, False),
            ("almeno 4,5s in cam", 4.5, False),
            ("La faccia dello streamer deve essere visibile per almeno 5 secondi", 5.0, False),
            ("Mostra la faccia per almeno 5 secondi", 5.0, False),
            ("faccia ... almeno 5 secondi", 5.0, False),
            ("volto ... 5s", 5.0, False),
            ("almeno 5 secondi di volto", 5.0, False),
            ("almeno 4,5 secondi con il volto visibile", 4.5, False),
            ("Marco's face must be visible for at least 5 seconds", 5.0, True),
            ("La faccia di Giulia visibile per almeno 5 secondi", 5.0, True),
            ("nelle clip si deve vedere per almeno 5 secondi la faccia di tizio", 5.0, True),
        ]
        for text, expected_sec, expected_id in cases:
            with self.subTest(text=text):
                self.assertAlmostEqual(clip_constraints.parse_min_face_seconds(text), expected_sec, places=2)
                parsed = clip_constraints.parse_face_duration_constraint(text)
                self.assertIsNotNone(parsed)
                assert parsed is not None
                self.assertEqual(parsed.identity_requested, expected_id)

        self.assertAlmostEqual(clip_constraints.effective_min_face_seconds(3.0, "face visible for 5s"), 5.0)
        self.assertAlmostEqual(clip_constraints.effective_min_face_seconds(7.5, "face visible for 5s"), 7.5)
        self.assertAlmostEqual(clip_constraints.effective_min_face_seconds(0.0, "boss fight"), 0.0)

    def test_parse_face_duration_non_matches_and_negatives(self) -> None:
        non_matches = [
            "",
            "Clips must include moments where a boss fight happens",
            "Clip must be at least 30 seconds long",
            "Clip must be 30 seconds long and talk about face",
            "No face visible for 5 seconds",
            "Clip senza faccia per almeno 5 secondi",
        ]
        for text in non_matches:
            with self.subTest(text=text):
                self.assertEqual(clip_constraints.parse_min_face_seconds(text), 0.0)

    def test_filter_clips_by_face_duration_auto_and_fixed(self) -> None:
        cfg = _sample_cfg()
        clips = [
            {"title": "clip_a", "start": "00:00:00.00", "end": "00:00:30.00", "hook": "A", "score": 8.0},
            {"title": "clip_b", "start": "00:01:00.00", "end": "00:01:30.00", "hook": "B", "score": 9.0},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            source = ws / "source.mp4"
            source.write_bytes(b"stub")

            buf_auto = io.StringIO()
            with (
                mock.patch.object(clip_constraints, "measure_face_visible_seconds", return_value=[6.0, 2.0]),
                mock.patch("sys.stdout", new=buf_auto),
            ):
                kept_auto = clip_constraints.filter_clips_by_face_duration(
                    clips, source, 5.0, cfg, "auto"
                )
            self.assertEqual([c["title"] for c in kept_auto], ["clip_a"])
            self.assertIn("[find] visual constraint (face >= 5.0s): kept 1/2 clip(s)", buf_auto.getvalue())
            self.assertEqual(set(kept_auto[0].keys()), {"title", "start", "end", "hook", "score"})

            buf_fixed = io.StringIO()
            with (
                mock.patch.object(clip_constraints, "measure_face_visible_seconds", return_value=[6.0, 2.0]),
                mock.patch("sys.stdout", new=buf_fixed),
            ):
                kept_fixed = clip_constraints.filter_clips_by_face_duration(
                    clips, source, 5.0, cfg, "fixed", max_clips=2
                )
            self.assertEqual(len(kept_fixed), 2)
            by_title = {c["title"]: c["score"] for c in kept_fixed}
            self.assertGreater(by_title["clip_a"], by_title["clip_b"])
            self.assertIn("[find] visual constraint (face >= 5.0s): kept 1/2 clip(s)", buf_fixed.getvalue())


class TestAutoModeWarningAndWebApi(unittest.TestCase):
    def test_auto_mode_logs_warning_and_runs_local_face_check(self) -> None:
        cfg = _sample_cfg()
        cfg["clips"]["min_seconds"] = 10
        cfg["clips"]["max_seconds"] = 25
        cfg["clips"]["auto_min_score"] = 1.0
        words = []
        t = 0.0
        sentences = [
            "We are walking around the town talking about nothing special today.",
            "Still just walking around looking at the trees and the sky.",
            "Wait the secret dragon boss fight is starting right now look out!",
            "Oh my god that dragon boss fight just obliterated the whole squad!",
        ]
        for sent in sentences:
            for w in sent.split():
                words.append({"word": w, "start": round(t, 2), "end": round(t + 0.45, 2)})
                t += 0.5
            t += 0.8

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "source.mp4").write_bytes(b"stub")
            (ws / "words.json").write_text(json.dumps(words), encoding="utf-8")
            (ws / "transcript.txt").write_text(
                "[00:00:00 - 00:00:15] We are walking around\n"
                "[00:00:16 - 00:00:35] dragon boss fight obliterated the whole squad\n",
                encoding="utf-8",
            )
            buf = io.StringIO()
            with (
                mock.patch.object(
                    clip_constraints, "measure_face_visible_seconds", side_effect=lambda _s, ivs, *_a, **_k: [6.0] * len(ivs)
                ) as m_face,
                mock.patch("sys.stdout", new=buf),
            ):
                clips = clip_finder.find_clips(
                    ws,
                    cfg,
                    mode="auto",
                    force=True,
                    max_clips=1,
                    count_mode="fixed",
                    ai_instructions="Nelle clip si deve vedere per almeno 5 secondi la faccia di tizio",
                )
            self.assertIsNotNone(clips)
            assert clips is not None
            self.assertEqual(len(clips), 1)
            self.assertTrue(m_face.called)
            out = buf.getvalue()
            self.assertIn(
                "[find] custom AI instructions require an LLM (--mode llm, hybrid, ollama, or manual) "
                "for semantic event matching; applying local face-duration check only.",
                out,
            )
            self.assertIn("[find] visual constraint (face >= 5.0s):", out)

    def test_web_api_forwards_cli_flags_and_persists_ui_state_without_touching_config(self) -> None:
        cfg = _sample_cfg()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "workspace"
            ws.mkdir(parents=True)
            (ws / "source.mp4").write_bytes(b"video")
            cfg_path = root / "config.json"
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            before_hash = hashlib.sha256(cfg_path.read_bytes()).hexdigest()

            with mock.patch.object(web_api, "CONFIG_PATH", cfg_path):
                req_with = web_api.RunPipelineRequest(
                    step="find",
                    mode="llm",
                    ai_instructions="  Faccia visibile per almeno 5 secondi  ",
                    min_face_seconds=3.5,
                )
                cmd_with, _, _ = web_api._build_main_command(req_with)
                self.assertIn("--ai-instructions", cmd_with)
                self.assertEqual(cmd_with[cmd_with.index("--ai-instructions") + 1], "Faccia visibile per almeno 5 secondi")
                self.assertIn("--min-face-seconds", cmd_with)
                self.assertEqual(cmd_with[cmd_with.index("--min-face-seconds") + 1], "3.5")

                req_empty = web_api.RunPipelineRequest(
                    step="find", mode="llm", ai_instructions="   ", min_face_seconds=0.0
                )
                cmd_empty, _, _ = web_api._build_main_command(req_empty)
                self.assertNotIn("--ai-instructions", cmd_empty)
                self.assertNotIn("--min-face-seconds", cmd_empty)

                with self.assertRaises(HTTPException) as neg_ctx:
                    web_api._build_main_command(web_api.RunPipelineRequest(step="find", min_face_seconds=-1.0))
                self.assertEqual(neg_ctx.exception.status_code, 400)

                put_res = web_api.api_put_ui_state(
                    {
                        "ai_instructions": "  La clip deve contenere momenti in cui succede X  ",
                        "min_face_seconds": 4.5,
                        "advanced_open": True,
                    }
                )
                self.assertTrue(put_res["ok"])
                self.assertEqual(
                    put_res["state"]["ai_instructions"],
                    "La clip deve contenere momenti in cui succede X",
                )
                self.assertEqual(put_res["state"]["min_face_seconds"], 4.5)
                loaded = web_api.api_get_ui_state()
                self.assertEqual(loaded["min_face_seconds"], 4.5)

                # config.json remains untouched
                self.assertEqual(hashlib.sha256(cfg_path.read_bytes()).hexdigest(), before_hash)

    def test_main_parser_accepts_ai_instructions_and_min_face_seconds(self) -> None:
        parser = main.build_parser()
        args = parser.parse_args(
            ["--step", "find", "--ai-instructions", "Volto visibile 3,5 sec", "--min-face-seconds", "5.0"]
        )
        self.assertEqual(args.ai_instructions, "Volto visibile 3,5 sec")
        self.assertAlmostEqual(args.min_face_seconds, 5.0)
        args_default = parser.parse_args(["--step", "find"])
        self.assertIsNone(args_default.ai_instructions)
        self.assertIsNone(args_default.min_face_seconds)


if __name__ == "__main__":
    unittest.main()
