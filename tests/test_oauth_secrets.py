"""Offline unit tests for oauth_secrets.py."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

import oauth_secrets


_ENV_KEYS = (
    "TIKTOK_CLIENT_KEY",
    "TIKTOK_CLIENT_SECRET",
    "YOUTUBE_CLIENT_ID",
    "YOUTUBE_CLIENT_SECRET",
)


def _clean_oauth_env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _ENV_KEYS}
    env.update(overrides)
    return env


class TestOAuthSecrets(unittest.TestCase):
    def test_resolution_priority_env_over_file_over_legacy_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            ws.mkdir(parents=True)
            legacy_cfg = {
                "tiktok": {
                    "client_key": "legacy_tt_key",
                    "client_secret": "legacy_tt_secret",
                    "redirect_uri": "http://127.0.0.1:8765/callback/",
                },
                "youtube": {
                    "client_id": "legacy_yt_id",
                    "client_secret": "legacy_yt_secret",
                    "redirect_uri": "http://127.0.0.1:8766/callback/",
                },
            }

            # 1. Legacy config fallback when env and file are absent
            with mock.patch.dict(os.environ, _clean_oauth_env(), clear=True):
                tk, ts, tr = oauth_secrets.resolve_tiktok_credentials(legacy_cfg, workspace=ws)
                yk, ys, yr = oauth_secrets.resolve_youtube_credentials(legacy_cfg, workspace=ws)
            self.assertEqual((tk, ts, tr), ("legacy_tt_key", "legacy_tt_secret", "http://127.0.0.1:8765/callback/"))
            self.assertEqual((yk, ys, yr), ("legacy_yt_id", "legacy_yt_secret", "http://127.0.0.1:8766/callback/"))

            # 2. workspace/oauth_secrets.json overrides legacy config
            oauth_secrets.save_oauth_secrets(
                ws,
                tiktok_client_key="file_tt_key",
                tiktok_client_secret="file_tt_secret",
                youtube_client_id="file_yt_id",
                youtube_client_secret="file_yt_secret",
            )
            with mock.patch.dict(os.environ, _clean_oauth_env(), clear=True):
                tk, ts, _ = oauth_secrets.resolve_tiktok_credentials(legacy_cfg, workspace=ws)
                yk, ys, _ = oauth_secrets.resolve_youtube_credentials(legacy_cfg, workspace=ws)
            self.assertEqual((tk, ts), ("file_tt_key", "file_tt_secret"))
            self.assertEqual((yk, ys), ("file_yt_id", "file_yt_secret"))

            # 3. Environment variables override both file and legacy config
            with mock.patch.dict(
                os.environ,
                _clean_oauth_env(
                    TIKTOK_CLIENT_KEY="env_tt_key",
                    TIKTOK_CLIENT_SECRET="env_tt_secret",
                    YOUTUBE_CLIENT_ID="env_yt_id",
                    YOUTUBE_CLIENT_SECRET="env_yt_secret",
                ),
                clear=True,
            ):
                tk, ts, _ = oauth_secrets.resolve_tiktok_credentials(legacy_cfg, workspace=ws)
                yk, ys, _ = oauth_secrets.resolve_youtube_credentials(legacy_cfg, workspace=ws)
            self.assertEqual((tk, ts), ("env_tt_key", "env_tt_secret"))
            self.assertEqual((yk, ys), ("env_yt_id", "env_yt_secret"))

    def test_permissions_0600_and_batch_root_workspace_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root_ws = Path(tmp) / "workspace"
            batch_ws = root_ws / "batch" / "01_demo_video"
            batch_ws.mkdir(parents=True)

            saved_path = oauth_secrets.save_oauth_secrets(
                batch_ws,
                tiktok_client_key="batch_tt_key",
                tiktok_client_secret="batch_tt_secret",
            )

            expected = (root_ws / oauth_secrets.SECRETS_FILENAME).resolve()
            self.assertEqual(saved_path.resolve(), expected)
            self.assertEqual(oauth_secrets.secrets_path(batch_ws).resolve(), expected)
            self.assertFalse((batch_ws / oauth_secrets.SECRETS_FILENAME).exists())

            mode = stat.S_IMODE(os.stat(saved_path).st_mode)
            self.assertEqual(mode, 0o600)

            loaded = oauth_secrets.load_oauth_secrets(batch_ws)
            self.assertEqual(loaded["tiktok"]["client_key"], "batch_tt_key")
            self.assertEqual(loaded["tiktok"]["client_secret"], "batch_tt_secret")

    def test_migration_clears_only_secret_fields_and_preserves_non_secret_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            ws = tmp_dir / "workspace"
            ws.mkdir(parents=True)
            cfg_path = tmp_dir / "config.json"

            # Pre-populate one existing YouTube secret to verify migration does not overwrite it
            oauth_secrets.save_oauth_secrets(ws, youtube_client_id="existing_yt_id")

            sample_cfg = {
                "paths": {"workspace": str(ws), "output": "output"},
                "whisper": {"model": "small.en", "language": "en"},
                "subtitles": {"font": "Montserrat ExtraBold", "highlight_color": "00FFFF"},
                "tiktok": {
                    "client_key": "migrated_tt_key",
                    "client_secret": "migrated_tt_secret",
                    "redirect_uri": "http://127.0.0.1:8765/callback/",
                    "post_mode": "direct",
                    "privacy_level": "PUBLIC_TO_EVERYONE",
                },
                "youtube": {
                    "client_id": "cfg_yt_id_should_not_overwrite",
                    "client_secret": "migrated_yt_secret",
                    "redirect_uri": "http://127.0.0.1:8766/callback/",
                    "privacy_status": "public",
                },
            }
            cfg_path.write_text(json.dumps(sample_cfg, indent=2) + "\n", encoding="utf-8")

            migrated = oauth_secrets.migrate_config_secrets(cfg_path, workspace=ws)
            self.assertTrue(migrated)

            after = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(after["tiktok"]["client_key"], "")
            self.assertEqual(after["tiktok"]["client_secret"], "")
            self.assertEqual(after["youtube"]["client_id"], "")
            self.assertEqual(after["youtube"]["client_secret"], "")

            # All non-secret keys remain bit-for-bit identical
            self.assertEqual(after["whisper"], sample_cfg["whisper"])
            self.assertEqual(after["subtitles"], sample_cfg["subtitles"])
            self.assertEqual(after["tiktok"]["redirect_uri"], sample_cfg["tiktok"]["redirect_uri"])
            self.assertEqual(after["tiktok"]["post_mode"], sample_cfg["tiktok"]["post_mode"])
            self.assertEqual(after["tiktok"]["privacy_level"], sample_cfg["tiktok"]["privacy_level"])
            self.assertEqual(after["youtube"]["redirect_uri"], sample_cfg["youtube"]["redirect_uri"])
            self.assertEqual(after["youtube"]["privacy_status"], sample_cfg["youtube"]["privacy_status"])

            stored = oauth_secrets.load_oauth_secrets(ws)
            self.assertEqual(stored["tiktok"]["client_key"], "migrated_tt_key")
            self.assertEqual(stored["tiktok"]["client_secret"], "migrated_tt_secret")
            self.assertEqual(stored["youtube"]["client_id"], "existing_yt_id")
            self.assertEqual(stored["youtube"]["client_secret"], "migrated_yt_secret")

            mode = stat.S_IMODE(os.stat(oauth_secrets.secrets_path(ws)).st_mode)
            self.assertEqual(mode, 0o600)

            # Second run is a no-op
            self.assertFalse(oauth_secrets.migrate_config_secrets(cfg_path, workspace=ws))

    def test_masking_and_sanitization_never_leak_raw_secrets(self) -> None:
        secret_key = "demo_key_value_9988"
        secret_val = "demo_secret_value_7766"

        hint = oauth_secrets.mask_hint(secret_val)
        self.assertEqual(hint, "••••7766")
        self.assertNotIn(secret_val, hint)
        self.assertEqual(oauth_secrets.mask_hint("abcd"), "••••")
        self.assertEqual(oauth_secrets.mask_hint(""), "")

        raw_err = (
            f'HTTP 401 {{"client_key":"{secret_key}","client_secret":"{secret_val}",'
            f'"access_token":"tok_abc123"}} bearer=hdr_secret_xyz'
        )
        sanitized = oauth_secrets.sanitize_error(raw_err, (secret_key, secret_val))
        self.assertNotIn(secret_key, sanitized)
        self.assertNotIn(secret_val, sanitized)
        self.assertNotIn("tok_abc123", sanitized)
        self.assertNotIn("hdr_secret_xyz", sanitized)
        self.assertIn("[REDACTED]", sanitized)


if __name__ == "__main__":
    unittest.main()
