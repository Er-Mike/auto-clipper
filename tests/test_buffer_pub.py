"""Offline unit tests for buffer_pub.py (zero network calls / zero live uploads)."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

import buffer_pub
import publisher
import scheduler
import web_api


def _clean_buffer_env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != buffer_pub.ENV_API_KEY}
    env.update(overrides)
    return env


class TestBufferPublisher(unittest.TestCase):
    def test_api_key_storage_0600_batch_root_resolution_and_env_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root_ws = Path(tmp) / "workspace"
            batch_ws = root_ws / "batch" / "01_test_slot"
            batch_ws.mkdir(parents=True)

            saved = buffer_pub.save_api_key(batch_ws, "buf_secret_token_1234567890")
            expected = (root_ws / buffer_pub.AUTH_FILENAME).resolve()
            self.assertEqual(saved.resolve(), expected)
            self.assertFalse((batch_ws / buffer_pub.AUTH_FILENAME).exists())

            mode = stat.S_IMODE(os.stat(saved).st_mode)
            self.assertEqual(mode, 0o600)

            with mock.patch.dict(os.environ, _clean_buffer_env(), clear=True):
                self.assertEqual(buffer_pub.load_api_key(batch_ws), "buf_secret_token_1234567890")
                self.assertEqual(buffer_pub.api_key_source(batch_ws), "file")

            with mock.patch.dict(
                os.environ,
                _clean_buffer_env(BUFFER_API_KEY="env_override_token_9999"),
                clear=True,
            ):
                self.assertEqual(buffer_pub.load_api_key(batch_ws), "env_override_token_9999")
                self.assertEqual(buffer_pub.api_key_source(batch_ws), "env")

            buffer_pub.clear_api_key(batch_ws)
            self.assertFalse(expected.exists())
            with mock.patch.dict(os.environ, _clean_buffer_env(), clear=True):
                self.assertEqual(buffer_pub.load_api_key(batch_ws), "")
                self.assertEqual(buffer_pub.api_key_source(batch_ws), "none")

    def test_mask_api_key_never_leaks_full_key(self) -> None:
        raw = "buf_live_super_secret_key_9876"
        masked = buffer_pub.mask_api_key(raw)
        self.assertNotIn(raw, masked)
        self.assertEqual(masked, "••••9876")
        self.assertEqual(buffer_pub.mask_api_key("shortkey"), "••••")
        self.assertEqual(buffer_pub.mask_api_key("ab"), "••••")
        self.assertEqual(buffer_pub.mask_api_key(""), "")

    def test_tus_upload_metadata_base64_encoding(self) -> None:
        hdr = buffer_pub.build_tus_upload_metadata("01_viral clip.mp4", "org_abc123")
        parts = dict(entry.split(" ", 1) for entry in hdr.split(","))
        self.assertEqual(set(parts.keys()), {"filename", "organizationId"})
        self.assertEqual(base64.b64decode(parts["filename"]).decode("utf-8"), "01_viral clip.mp4")
        self.assertEqual(base64.b64decode(parts["organizationId"]).decode("utf-8"), "org_abc123")

    def test_publish_item_dry_run_validates_and_makes_no_network_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            ws.mkdir(parents=True)
            mp4 = Path(tmp) / "01_clutch_play.mp4"
            mp4.write_bytes(b"fake-mp4-data")

            buffer_pub.save_api_key(ws, "buf_dummy_key_abcdefgh")
            cfg = {
                "buffer": {
                    "enabled": True,
                    "api_url": "https://api.buffer.com",
                    "upload_url": "https://uploads.buffer.com/uploads",
                    "organization_id": "org_123",
                    "channel_id": "ch_tiktok_456",
                    "post_mode": "shareNow",
                    "scheduling_type": "automatic",
                    "include_hashtags": True,
                    "thumbnail_offset_ms": 1000,
                    "timeout_seconds": 180,
                }
            }
            item = {
                "stem": "01_clutch_play",
                "mp4_path": mp4,
                "post_title": "Insane clutch moment",
                "description": "Watch until the end.",
                "hashtags": ["#fyp", "viral"],
            }

            with mock.patch.dict(os.environ, _clean_buffer_env(), clear=True), mock.patch(
                "buffer_pub.requests.post", side_effect=AssertionError("No network calls allowed in dry-run")
            ):
                res = buffer_pub.publish_item(item, cfg, ws, dry_run=True)

            self.assertTrue(res.ok)
            self.assertTrue(res.dry_run)
            self.assertEqual(res.status, "DRY_RUN")
            self.assertEqual(res.channel_id, "ch_tiktok_456")
            self.assertEqual(res.organization_id, "org_123")
            self.assertEqual(res.mode, "shareNow")
            self.assertIn("Insane clutch moment", res.caption)
            self.assertIn("#fyp", res.caption)
            self.assertIn("#viral", res.caption)

    def test_upload_403_reports_assets_write_scope_and_redacts_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mp4 = Path(tmp) / "clip.mp4"
            mp4.write_bytes(b"0123456789")
            secret = "buf_top_secret_token_xyz"

            fake_resp = mock.Mock()
            fake_resp.status_code = 403
            fake_resp.text = f"forbidden token={secret}"

            with mock.patch("buffer_pub.requests.post", return_value=fake_resp):
                with self.assertRaises(RuntimeError) as ctx:
                    buffer_pub.upload_video_asset(mp4, "org_1", secret, {})
            msg = str(ctx.exception)
            self.assertIn("assets:write", msg)
            self.assertNotIn(secret, msg)

    def test_mocked_connection_and_single_upload_create_post(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            ws.mkdir(parents=True)
            mp4 = Path(tmp) / "clip.mp4"
            mp4.write_bytes(b"mp4bytes")
            secret = "buf_mock_key_99998888"
            buffer_pub.save_api_key(ws, secret)

            cfg = {
                "buffer": {
                    "enabled": True,
                    "api_url": "https://api.buffer.com",
                    "upload_url": "https://uploads.buffer.com/uploads",
                    "organization_id": "org_1",
                    "channel_id": "ch_tt",
                    "post_mode": "shareNow",
                    "scheduling_type": "automatic",
                    "include_hashtags": True,
                    "thumbnail_offset_ms": 1500,
                    "timeout_seconds": 60,
                }
            }

            org_resp = mock.Mock(
                status_code=200,
                json=lambda: {"data": {"account": {"id": "acc_1", "organizations": [{"id": "org_1", "name": "Main"}]}}},
            )
            ch_resp = mock.Mock(
                status_code=200,
                json=lambda: {
                    "data": {
                        "channels": [
                            {
                                "id": "ch_ig",
                                "name": "insta",
                                "displayName": "Insta",
                                "service": "instagram",
                                "isLocked": False,
                                "isDisconnected": False,
                                "isQueuePaused": False,
                            },
                            {
                                "id": "ch_tt",
                                "name": "mytt",
                                "displayName": "@mytt",
                                "service": "tiktok",
                                "isLocked": False,
                                "isDisconnected": False,
                                "isQueuePaused": False,
                            },
                        ]
                    }
                },
            )
            with mock.patch.dict(os.environ, _clean_buffer_env(), clear=True), mock.patch(
                "buffer_pub.requests.post", side_effect=[org_resp, ch_resp]
            ):
                conn = buffer_pub.test_connection(cfg, ws)
            self.assertTrue(conn["ok"])
            self.assertEqual(conn["channels"][0]["id"], "ch_tt")
            self.assertTrue(conn["channels"][0]["is_tiktok"])

            upload_resp = mock.Mock(status_code=201, json=lambda: {"id": "asset_777"})
            create_resp = mock.Mock(
                status_code=200,
                json=lambda: {
                    "data": {"createPost": {"post": {"id": "post_999", "text": "Hello", "dueAt": None}}}
                },
            )
            with mock.patch.dict(os.environ, _clean_buffer_env(), clear=True), mock.patch(
                "buffer_pub.requests.post", side_effect=[upload_resp, create_resp]
            ) as mock_post:
                res = buffer_pub.publish_item(
                    {"stem": "clip", "mp4_path": mp4, "post_title": "Hello", "hashtags": ["fyp"]},
                    cfg,
                    ws,
                    dry_run=False,
                )

            self.assertTrue(res.ok)
            self.assertEqual(res.post_id, "post_999")
            self.assertEqual(res.asset_id, "asset_777")
            self.assertEqual(res.status, "PUBLISHED_BUFFER")

            # Verify GraphQL createPost variables structure
            gql_call = mock_post.call_args_list[1]
            sent_input = gql_call.kwargs["json"]["variables"]["input"]
            self.assertEqual(sent_input["channelId"], "ch_tt")
            self.assertEqual(sent_input["mode"], "shareNow")
            self.assertEqual(sent_input["schedulingType"], "automatic")
            self.assertEqual(
                sent_input["assets"],
                [{"video": {"id": "asset_777", "metadata": {"thumbnailOffset": 1500}}}],
            )

    def test_buffer_auth_protected_in_scheduler_and_web_api(self) -> None:
        self.assertIn("buffer_auth.json", scheduler.PROTECTED_FILENAMES)
        self.assertIn("buffer_auth.json", web_api.PROTECTED_WORKSPACE_FILES)
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            ws.mkdir(parents=True)
            protected = web_api._protected_workspace_paths(ws)
            self.assertIn((ws / "buffer_auth.json").resolve(), protected)

    def test_publisher_accepts_buffer_platform(self) -> None:
        self.assertIn("buffer", publisher.PLATFORMS)
        self.assertIn("buffer", publisher.NON_TIKTOK_PLATFORMS)
        self.assertEqual(publisher.parse_platforms("buffer,tiktok"), ["buffer", "tiktok"])
        self.assertIn("buffer", publisher.parse_platforms("all"))

    def test_chunked_tus_upload_and_mutation_error_and_batch_resilience(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            ws.mkdir(parents=True)
            mp4 = Path(tmp) / "big_clip.mp4"
            mp4.write_bytes(b"0123456789ABCDEF")  # 16 bytes
            secret = "buf_chunk_secret_123456"
            buffer_pub.save_api_key(ws, secret)

            create_resp = mock.Mock(status_code=201, headers={"Location": "https://uploads.buffer.com/uploads/u1"})
            patch1 = mock.Mock(status_code=204, headers={"Upload-Offset": "10"})
            patch2 = mock.Mock(status_code=200, headers={"Upload-Offset": "16"}, json=lambda: {"id": "asset_big"})

            with mock.patch.object(buffer_pub, "SINGLE_UPLOAD_MAX_BYTES", 8), mock.patch.object(
                buffer_pub, "TUS_CHUNK_BYTES", 10
            ), mock.patch("buffer_pub.requests.post", return_value=create_resp), mock.patch(
                "buffer_pub.requests.patch", side_effect=[patch1, patch2]
            ) as mock_patch:
                asset = buffer_pub.upload_video_asset(mp4, "org_1", secret, {})

            self.assertEqual(asset["id"], "asset_big")
            self.assertEqual(mock_patch.call_count, 2)
            self.assertEqual(mock_patch.call_args_list[0].kwargs["headers"]["Upload-Offset"], "0")
            self.assertEqual(mock_patch.call_args_list[1].kwargs["headers"]["Upload-Offset"], "10")

            # GraphQL MutationError surfacing & 429 retry
            rate_resp = mock.Mock(status_code=429, headers={"Retry-After": "0.5"}, text="rate limited")
            mut_err_resp = mock.Mock(
                status_code=200,
                json=lambda: {"data": {"createPost": {"message": "Channel is disconnected"}}},
            )
            with mock.patch("buffer_pub.time.sleep") as mock_sleep, mock.patch(
                "buffer_pub.requests.post", side_effect=[rate_resp, mut_err_resp]
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    buffer_pub._graphql(secret, buffer_pub.MUTATION_CREATE_POST, {"input": {}})
            mock_sleep.assert_called_once()
            self.assertIn("Channel is disconnected", str(ctx.exception))
            self.assertNotIn(secret, str(ctx.exception))

            # publish_batch catches per-clip failure without aborting subsequent clips
            cfg = {
                "buffer": {
                    "enabled": True,
                    "organization_id": "org_1",
                    "channel_id": "ch_1",
                    "post_mode": "shareNow",
                }
            }
            items = [
                {"stem": "missing", "mp4_path": Path(tmp) / "does_not_exist.mp4"},
                {"stem": "ok_clip", "mp4_path": mp4, "post_title": "Good clip"},
            ]
            with mock.patch.dict(os.environ, _clean_buffer_env(), clear=True):
                batch_res = buffer_pub.publish_batch(items, cfg, ws, dry_run=True)
            self.assertEqual(len(batch_res), 2)
            self.assertFalse(batch_res[0].ok)
            self.assertEqual(batch_res[0].status, "FAILED")
            self.assertTrue(batch_res[1].ok)
            self.assertEqual(batch_res[1].status, "DRY_RUN")

    def test_web_api_buffer_config_and_test_endpoints_never_leak_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            ws = tmp_dir / "workspace"
            out = tmp_dir / "output"
            ws.mkdir(parents=True)
            out.mkdir(parents=True)
            cfg_path = tmp_dir / "config.json"
            base_cfg = {
                "paths": {"workspace": str(ws), "output": str(out)},
                "tiktok": {"client_key": "", "client_secret": "", "redirect_uri": "http://127.0.0.1:8765/callback/"},
                "youtube": {"client_id": "", "client_secret": ""},
                "instagram": {},
                "buffer": dict(buffer_pub.DEFAULT_BUFFER_CFG),
            }
            cfg_path.write_text(json.dumps(base_cfg, indent=2) + "\n", encoding="utf-8")

            secret = "buf_web_api_secret_554433"
            with mock.patch.dict(os.environ, _clean_buffer_env(), clear=True), mock.patch.object(
                web_api, "CONFIG_PATH", cfg_path
            ):
                # Publish status returns complete buffer block even before any key is saved
                empty_st = web_api.api_publish_status()
                for required_key in (
                    "has_api_key",
                    "api_key_hint",
                    "enabled",
                    "organization_id",
                    "channel_id",
                    "post_mode",
                    "connected",
                ):
                    self.assertIn(required_key, empty_st["buffer"])
                self.assertFalse(empty_st["buffer"]["has_api_key"])
                self.assertFalse(empty_st["buffer"]["connected"])

                save_res = web_api.api_save_buffer_config(
                    web_api.BufferConfigRequest(
                        api_key=secret,
                        enabled=True,
                        organization_id="org_9",
                        channel_id="ch_tt_9",
                        post_mode="addToQueue",
                    )
                )
                self.assertTrue(save_res["ok"])
                self.assertTrue(save_res["config"]["has_api_key"])
                self.assertTrue(save_res["config"]["connected"])
                self.assertEqual(save_res["config"]["api_key_hint"], "••••4433")
                self.assertNotIn(secret, json.dumps(save_res))

                # Ensure config.json stays factory-untouched (no api_key, no mutation)
                written_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(written_cfg, base_cfg)
                self.assertNotIn("api_key", written_cfg["buffer"])
                self.assertNotIn(secret, cfg_path.read_text(encoding="utf-8"))

                # Non-secret Buffer overrides live strictly in workspace/config.local.json without api_key
                local_cfg_path = ws / "config.local.json"
                self.assertTrue(local_cfg_path.is_file())
                local_cfg = json.loads(local_cfg_path.read_text(encoding="utf-8"))
                self.assertNotIn("api_key", local_cfg.get("buffer", {}))
                self.assertNotIn(secret, local_cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(local_cfg["buffer"]["channel_id"], "ch_tt_9")
                self.assertEqual(local_cfg["buffer"]["post_mode"], "addToQueue")

                # Ensure workspace/buffer_auth.json has 0600 permissions
                bpath = ws / "buffer_auth.json"
                self.assertTrue(bpath.is_file())
                self.assertEqual(stat.S_IMODE(os.stat(bpath).st_mode), 0o600)

                # Publish status exposes safe buffer fields including connected=True
                pub_st = web_api.api_publish_status()
                self.assertTrue(pub_st["buffer"]["has_api_key"])
                self.assertTrue(pub_st["buffer"]["connected"])
                self.assertEqual(pub_st["buffer"]["api_key_hint"], "••••4433")
                self.assertEqual(pub_st["buffer"]["channel_id"], "ch_tt_9")
                self.assertNotIn(secret, json.dumps(pub_st))

                # Buffer test endpoint delegates to buffer_pub.test_connection
                fake_conn = {
                    "ok": True,
                    "organizations": [{"id": "org_9", "name": "Studio"}],
                    "channels": [{"id": "ch_tt_9", "organization_id": "org_9", "service": "tiktok", "is_tiktok": True}],
                    "error": "",
                }
                with mock.patch("buffer_pub.test_connection", return_value=fake_conn) as mock_tc:
                    test_res = web_api.api_publish_buffer_test(None)
                self.assertEqual(test_res, fake_conn)
                mock_tc.assert_called_once()


if __name__ == "__main__":
    unittest.main()
