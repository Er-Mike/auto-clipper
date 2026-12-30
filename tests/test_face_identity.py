"""Deterministic offline unit tests for Reference Photos & Local Face Identity Recognition (SFace)."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import cv2
import numpy as np
from fastapi import HTTPException

import clip_constraints
import clip_finder
import face_identity
import main
import scheduler
import web_api


def _make_sample_jpg_bytes(seed: int = 1) -> bytes:
    rng = np.random.default_rng(seed)
    img = rng.integers(30, 220, size=(120, 120, 3), dtype=np.uint8)
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    return bytes(buf.tobytes())


class _FakeDetector:
    """Deterministic fake YuNet detector returning synthetic face boxes without ONNX files."""
    def __init__(self, boxes_by_intensity: dict[int, np.ndarray] | None = None):
        self.boxes_by_intensity = boxes_by_intensity or {}

    def setInputSize(self, _size):
        return None

    def detect(self, img):
        key = int(img[0, 0, 0])
        if key in self.boxes_by_intensity:
            return 1, self.boxes_by_intensity[key]
        return 0, None


class _FakeRecognizer:
    """Deterministic fake SFace recognizer computing cosine similarity over synthetic 1x4 embeddings."""
    def alignCrop(self, img, face_row):
        # Pass tag encoded in face_row[0] into a tiny crop array
        return np.full((8, 8, 3), int(face_row[0]), dtype=np.uint8)

    def feature(self, aligned):
        tag = int(aligned[0, 0, 0])
        if tag == 10:  # Tizio
            return np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)
        if tag == 20:  # Other person
            return np.array([[0.0, 1.0, 0.0, 0.0]], dtype=np.float32)
        return np.array([[0.0, 0.0, 1.0, 0.0]], dtype=np.float32)

    def match(self, a, b, _metric):
        a_f = a.reshape(-1).astype(np.float64)
        b_f = b.reshape(-1).astype(np.float64)
        denom = float(np.linalg.norm(a_f) * np.linalg.norm(b_f))
        return float(np.dot(a_f, b_f) / denom) if denom > 0 else 0.0


def _sample_cfg() -> dict:
    return {
        "paths": {"workspace": "workspace", "output": "output"},
        "whisper": {"model": "small.en", "language": "en"},
        "clips": {
            "count_mode": "auto",
            "auto_min_score": 6.0,
            "auto_allow_zero": True,
            "min_seconds": 25,
            "max_seconds": 60,
            "max_clips": 8,
            "dedupe_overlap_ratio": 0.5,
            "end_pad_seconds": 0.8,
            "ai_instructions": "",
            "min_face_seconds": 0.0,
            "face_match_threshold": 0.363,
        },
        "tiktok": {
            "client_key": "",
            "client_secret": "",
            "redirect_uri": "http://127.0.0.1:8765/callback/",
            "default_hashtags": ["fyp", "viral", "foryou", "clips"],
        },
    }


class TestFaceRefStoreAndResolution(unittest.TestCase):
    def test_save_list_get_delete_and_batch_root_unwrapping(self) -> None:
        fake_emb = np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)
        jpg = _make_sample_jpg_bytes(1)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            batch_ws = ws / "batch" / "01_slot"
            batch_ws.mkdir(parents=True)

            with mock.patch.object(face_identity, "extract_primary_embedding", return_value=fake_emb):
                e1 = face_identity.save_face_ref(ws, "Tizio", jpg, ".jpg")
                e2 = face_identity.save_face_ref(ws, "Tizio", _make_sample_jpg_bytes(2), ".jpg")

            self.assertEqual(e1["slug"], "tizio")
            self.assertEqual(e2["slug"], "tizio_2")
            self.assertEqual(e1["name"], "Tizio")

            listed = face_identity.list_face_refs(ws)
            self.assertEqual([it["slug"] for it in listed], ["tizio", "tizio_2"])
            # Batch slot resolves back to root workspace/face_refs/
            self.assertEqual(face_identity.list_face_refs(batch_ws), listed)

            # Safe lookup & anti-traversal
            p1 = face_identity.get_face_ref_path(ws, "tizio")
            self.assertIsNotNone(p1)
            assert p1 is not None
            self.assertTrue(p1.is_file())
            self.assertIsNone(face_identity.get_face_ref_path(ws, "../oauth_secrets.json"))
            self.assertIsNone(face_identity.get_face_ref_path(ws, "does_not_exist"))

            # Validation error when no face detected
            with mock.patch.object(face_identity, "extract_primary_embedding", return_value=None):
                with self.assertRaises(ValueError) as ctx:
                    face_identity.save_face_ref(ws, "NoFace", jpg, ".jpg")
            self.assertIn("No face detected", str(ctx.exception))

            # Delete removes entry and image file
            self.assertTrue(face_identity.delete_face_ref(ws, "tizio"))
            self.assertFalse(p1.exists())
            self.assertEqual([it["slug"] for it in face_identity.list_face_refs(ws)], ["tizio_2"])
            self.assertFalse(face_identity.delete_face_ref(ws, "tizio"))

    def test_resolve_target_refs_bilingual_auto_match_and_explicit(self) -> None:
        fake_emb = np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            ws.mkdir(parents=True)
            ext_photo = Path(tmp) / "custom_guest.jpg"
            ext_photo.write_bytes(_make_sample_jpg_bytes(9))

            with mock.patch.object(face_identity, "extract_primary_embedding", return_value=fake_emb):
                face_identity.save_face_ref(ws, "Tizio", _make_sample_jpg_bytes(1), ".jpg")
                face_identity.save_face_ref(ws, "Marco", _make_sample_jpg_bytes(2), ".jpg")

            # Italian auto-match
            refs_it = face_identity.resolve_target_refs(
                ws, "nelle clip si deve vedere per almeno 5 secondi la faccia di tizio"
            )
            self.assertEqual([r.name for r in refs_it], ["Tizio"])

            # English possessive auto-match
            refs_en = face_identity.resolve_target_refs(ws, "Tizio's face visible for 5s")
            self.assertEqual([r.name for r in refs_en], ["Tizio"])

            # Non-word-boundary substring should not match
            self.assertEqual(face_identity.resolve_target_refs(ws, "ottimizzazione delle clip"), [])

            # Explicit name + direct file path
            refs_exp = face_identity.resolve_target_refs(ws, "", ["Marco", str(ext_photo)])
            self.assertEqual([r.name for r in refs_exp], ["Marco", "custom_guest"])


class TestSyntheticIdentityMatchingAndFallback(unittest.TestCase):
    def test_frame_matches_target_and_visual_filter_logs_target_name(self) -> None:
        # Synthetic detector: frame pixel 10 -> face tag 10 (Tizio), pixel 20 -> face tag 20 (other)
        det = _FakeDetector({
            10: np.array([[10.0, 10.0, 40.0, 40.0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0.99]], dtype=np.float32),
            20: np.array([[20.0, 10.0, 40.0, 40.0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0.99]], dtype=np.float32),
        })
        rec = _FakeRecognizer()
        tizio_emb = np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)
        tizio_ref = face_identity.FaceRef(slug="tizio", name="Tizio", filename="tizio.jpg", path=Path("tizio.jpg"))

        frame_tizio = np.full((64, 64, 3), 10, dtype=np.uint8)
        frame_other = np.full((64, 64, 3), 20, dtype=np.uint8)
        frame_empty = np.zeros((64, 64, 3), dtype=np.uint8)

        self.assertTrue(face_identity.frame_matches_target(frame_tizio, [(tizio_ref, tizio_emb)], det, rec))
        self.assertFalse(face_identity.frame_matches_target(frame_other, [(tizio_ref, tizio_emb)], det, rec))
        self.assertFalse(face_identity.frame_matches_target(frame_empty, [(tizio_ref, tizio_emb)], det, rec))

        # filter_clips_by_face_duration with target_refs logs face='Tizio' and falls back cleanly on error
        cfg = _sample_cfg()
        clips = [
            {"title": "clip_tizio", "start": "00:00:00.00", "end": "00:00:30.00", "hook": "A", "score": 8.0},
            {"title": "clip_other", "start": "00:01:00.00", "end": "00:01:30.00", "hook": "B", "score": 9.0},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            src = ws / "source.mp4"
            src.write_bytes(b"stub")

            buf = io.StringIO()
            with (
                mock.patch.object(face_identity, "measure_target_face_seconds", return_value=[6.0, 1.0]),
                mock.patch("sys.stdout", new=buf),
            ):
                kept = clip_constraints.filter_clips_by_face_duration(
                    clips, src, 5.0, cfg, "auto", target_refs=[tizio_ref], workspace=ws
                )
            self.assertEqual([c["title"] for c in kept], ["clip_tizio"])
            self.assertIn("[find] visual constraint (face='Tizio' >= 5.0s): kept 1/2 clip(s)", buf.getvalue())

            # Graceful offline fallback to generic MediaPipe face-duration check
            buf_fb = io.StringIO()
            with (
                mock.patch.object(face_identity, "measure_target_face_seconds", side_effect=RuntimeError("offline")),
                mock.patch.object(clip_constraints, "measure_face_visible_seconds", return_value=[6.0, 6.0]),
                mock.patch("sys.stdout", new=buf_fb),
            ):
                kept_fb = clip_constraints.filter_clips_by_face_duration(
                    clips, src, 5.0, cfg, "auto", target_refs=[tizio_ref], workspace=ws
                )
            self.assertEqual(len(kept_fb), 2)
            self.assertIn("falling back to generic face detection", buf_fb.getvalue())


class TestCacheInvalidationProtectionAndApi(unittest.TestCase):
    def test_clips_need_refresh_invalidates_when_face_refs_change(self) -> None:
        cfg = _sample_cfg()
        fake_emb = np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            transcript = ws / "transcript.txt"
            clips_path = ws / "clips.json"
            transcript.write_text("[00:00:00 - 00:00:30] Hello\n", encoding="utf-8")
            clips_path.write_text(
                json.dumps([{"title": "hello", "start": "00:00:00", "end": "00:00:30", "hook": "Hi", "score": 8.0}]),
                encoding="utf-8",
            )
            with mock.patch.object(face_identity, "extract_primary_embedding", return_value=fake_emb):
                face_identity.save_face_ref(ws, "Tizio", _make_sample_jpg_bytes(1), ".jpg")
                face_identity.save_face_ref(ws, "Marco", _make_sample_jpg_bytes(2), ".jpg")

            clip_finder._write_clips_meta(
                ws, clips_path, transcript, "auto", 8, cfg["clips"], 1,
                count_mode="auto", min_score=6.0, face_refs=[],
            )
            self.assertFalse(clip_finder.clips_need_refresh(ws, cfg, "auto", 8, face_refs=[]))
            self.assertTrue(clip_finder.clips_need_refresh(ws, cfg, "auto", 8, face_refs=["Tizio"]))

            clip_finder._write_clips_meta(
                ws, clips_path, transcript, "auto", 8, cfg["clips"], 1,
                count_mode="auto", min_score=6.0, face_refs=["Tizio"],
            )
            self.assertFalse(clip_finder.clips_need_refresh(ws, cfg, "auto", 8, face_refs=["Tizio"]))
            self.assertTrue(clip_finder.clips_need_refresh(ws, cfg, "auto", 8, face_refs=["Marco"]))
            self.assertTrue(clip_finder.clips_need_refresh(ws, cfg, "auto", 8, face_refs=[]))

    def test_face_refs_and_models_survive_cache_clear_and_scheduler_cleanup(self) -> None:
        self.assertIn("face_refs", scheduler.PROTECTED_FILENAMES)
        self.assertIn("models", scheduler.PROTECTED_FILENAMES)
        self.assertIn("face_refs", web_api.PROTECTED_WORKSPACE_FILES)
        self.assertIn("models", web_api.PROTECTED_WORKSPACE_FILES)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            out = Path(tmp) / "output"
            ws.mkdir(parents=True)
            out.mkdir(parents=True)
            (ws / "face_refs").mkdir()
            (ws / "face_refs" / "tizio.jpg").write_bytes(b"img")
            (ws / "models").mkdir()
            (ws / "models" / "face_detection_yunet_2023mar.onnx").write_bytes(b"onnx")
            (ws / "source.mp4").write_bytes(b"video" * 100)

            entries, _ = web_api._scan_workspace_cache(ws)
            names = {e["name"] for e in entries}
            self.assertNotIn("face_refs", names)
            self.assertNotIn("models", names)

            web_api._clear_workspace_cache(ws)
            self.assertFalse((ws / "source.mp4").exists())
            self.assertTrue((ws / "face_refs" / "tizio.jpg").is_file())
            self.assertTrue((ws / "models" / "face_detection_yunet_2023mar.onnx").is_file())

            scheduler.clean_batch_media_caches(ws, {"maintenance": {}}, output=out, manual=True)
            self.assertTrue((ws / "face_refs" / "tizio.jpg").is_file())
            self.assertTrue((ws / "models" / "face_detection_yunet_2023mar.onnx").is_file())

    def test_web_api_endpoints_and_cli_forwarding(self) -> None:
        cfg = _sample_cfg()
        fake_emb = np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)
        jpg = _make_sample_jpg_bytes(7)

        class _FakeReq:
            def __init__(self, body: bytes, content_type: str):
                self._body = body
                self.headers = {"content-type": content_type}

            async def body(self) -> bytes:
                return self._body

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "workspace"
            ws.mkdir(parents=True)
            (ws / "source.mp4").write_bytes(b"video")
            cfg_path = root / "config.json"
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            before_hash = hashlib.sha256(cfg_path.read_bytes()).hexdigest()

            with (
                mock.patch.object(web_api, "CONFIG_PATH", cfg_path),
                mock.patch.object(face_identity, "extract_primary_embedding", return_value=fake_emb),
            ):
                # JSON base64 upload
                json_body = json.dumps({
                    "name": "Tizio",
                    "filename": "tizio.jpg",
                    "image_base64": "data:image/jpeg;base64," + base64.b64encode(jpg).decode("ascii"),
                }).encode("utf-8")
                res1 = asyncio.run(web_api.api_create_face_ref(_FakeReq(json_body, "application/json")))
                self.assertTrue(res1["ok"])
                self.assertEqual(res1["item"]["slug"], "tizio")
                self.assertEqual(res1["item"]["url"], "/api/face-refs/tizio/image")

                # Multipart upload (stdlib parser, zero python-multipart needed)
                boundary = "----TestBoundary123"
                mp_body = (
                    f"--{boundary}\r\n"
                    'Content-Disposition: form-data; name="name"\r\n\r\n'
                    "Marco\r\n"
                    f"--{boundary}\r\n"
                    'Content-Disposition: form-data; name="file"; filename="marco.jpg"\r\n'
                    "Content-Type: image/jpeg\r\n\r\n"
                ).encode("utf-8") + jpg + f"\r\n--{boundary}--\r\n".encode("utf-8")
                res2 = asyncio.run(
                    web_api.api_create_face_ref(_FakeReq(mp_body, f"multipart/form-data; boundary={boundary}"))
                )
                self.assertTrue(res2["ok"])
                self.assertEqual(res2["item"]["slug"], "marco")

                # List & serve image
                listed = web_api.api_list_face_refs()["items"]
                self.assertEqual([it["slug"] for it in listed], ["tizio", "marco"])
                img_resp = web_api.api_get_face_ref_image("tizio")
                self.assertEqual(img_resp.media_type, "image/jpeg")

                with self.assertRaises(HTTPException) as bad_slug:
                    web_api.api_get_face_ref_image("../secret")
                self.assertEqual(bad_slug.exception.status_code, 404)

                # Forward --face-ref in command builder
                cmd, _, _ = web_api._build_main_command(
                    web_api.RunPipelineRequest(step="find", face_refs=["tizio", "marco"])
                )
                self.assertIn("--face-ref", cmd)
                self.assertEqual(cmd[cmd.index("--face-ref") + 1], "tizio,marco")

                cmd_empty, _, _ = web_api._build_main_command(web_api.RunPipelineRequest(step="find"))
                self.assertNotIn("--face-ref", cmd_empty)

                # Persist face_refs in ui_state.json without touching config.json
                st = web_api.api_put_ui_state({"face_refs": ["tizio"]})["state"]
                self.assertEqual(st["face_refs"], ["tizio"])
                self.assertEqual(hashlib.sha256(cfg_path.read_bytes()).hexdigest(), before_hash)

                # Delete endpoint
                del_res = web_api.api_delete_face_ref("tizio")
                self.assertEqual(del_res, {"ok": True, "deleted": "tizio"})
                self.assertEqual([it["slug"] for it in web_api.api_list_face_refs()["items"]], ["marco"])

        # CLI parser
        parser = main.build_parser()
        args = parser.parse_args(["--step", "find", "--face-ref", "Tizio,Marco"])
        self.assertEqual(args.face_ref, "Tizio,Marco")


if __name__ == "__main__":
    unittest.main()
