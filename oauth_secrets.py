"""Unified local OAuth app secrets store (workspace/oauth_secrets.json, mode 0600).

Resolution priority for TikTok (client_key, client_secret) and YouTube (client_id, client_secret):
  1. Environment variables (TIKTOK_CLIENT_KEY, TIKTOK_CLIENT_SECRET, YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET)
  2. workspace/oauth_secrets.json (permissions 0600, root workspace resolved even from workspace/batch/<id>/)
  3. Read-only legacy fallback to non-empty values in config.json

Secrets are never printed to logs, written back into config.json, or returned raw by status helpers.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re

PROJECT_ROOT = Path(__file__).resolve().parent
SECRETS_FILENAME = "oauth_secrets.json"
OAUTH_SECRETS_FILENAME = SECRETS_FILENAME

DEFAULT_TIKTOK_REDIRECT_URI = "http://127.0.0.1:8765/callback/"
DEFAULT_YOUTUBE_REDIRECT_URI = "http://127.0.0.1:8766/callback/"


def _resolve_root_workspace(workspace: Path | str | None = None) -> Path:
    """Resolve root workspace dir, unwrapping workspace/batch/<id> slots when invoked from a batch dir."""
    ws = (PROJECT_ROOT / "workspace") if workspace is None else Path(workspace).expanduser()
    if not ws.is_absolute():
        ws = PROJECT_ROOT / ws
    ws = ws.resolve()
    if ws.parent.name == "batch" and ws.parent.parent.exists():
        return ws.parent.parent
    return ws


def secrets_path(workspace: Path | str | None = None) -> Path:
    """Return path to root workspace/oauth_secrets.json (permissions 0600)."""
    return _resolve_root_workspace(workspace) / SECRETS_FILENAME


def _write_private_json(path: Path, data: dict) -> None:
    """Atomically write JSON with 0600 permissions so secrets are never world-readable."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        if path.exists():
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass


def load_oauth_secrets(workspace: Path | str | None = None) -> dict[str, dict[str, str]]:
    """Load OAuth app credentials from workspace/oauth_secrets.json."""
    result: dict[str, dict[str, str]] = {
        "tiktok": {"client_key": "", "client_secret": ""},
        "youtube": {"client_id": "", "client_secret": ""},
    }
    path = secrets_path(workspace)
    if not path.is_file():
        return result
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return result
    if not isinstance(raw, dict):
        return result

    tt = raw.get("tiktok")
    if isinstance(tt, dict):
        result["tiktok"]["client_key"] = str(tt.get("client_key") or "").strip()
        result["tiktok"]["client_secret"] = str(tt.get("client_secret") or "").strip()

    yt = raw.get("youtube")
    if isinstance(yt, dict):
        result["youtube"]["client_id"] = str(yt.get("client_id") or "").strip()
        result["youtube"]["client_secret"] = str(yt.get("client_secret") or "").strip()

    return result


def save_oauth_secrets(
    workspace: Path | str | None = None,
    *,
    tiktok_client_key: str | None = None,
    tiktok_client_secret: str | None = None,
    youtube_client_id: str | None = None,
    youtube_client_secret: str | None = None,
) -> Path:
    """Merge and atomically persist OAuth app credentials in workspace/oauth_secrets.json (0600)."""
    path = secrets_path(workspace)
    existing_raw: dict = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_raw = loaded
        except (OSError, ValueError):
            existing_raw = {}

    current = load_oauth_secrets(path.parent)
    if tiktok_client_key is not None:
        current["tiktok"]["client_key"] = str(tiktok_client_key).strip()
    if tiktok_client_secret is not None:
        current["tiktok"]["client_secret"] = str(tiktok_client_secret).strip()
    if youtube_client_id is not None:
        current["youtube"]["client_id"] = str(youtube_client_id).strip()
    if youtube_client_secret is not None:
        current["youtube"]["client_secret"] = str(youtube_client_secret).strip()

    existing_raw["tiktok"] = current["tiktok"]
    existing_raw["youtube"] = current["youtube"]
    _write_private_json(path, existing_raw)
    return path


def _extract_block(cfg: dict | None, section: str) -> dict:
    if not isinstance(cfg, dict):
        return {}
    sub = cfg.get(section)
    if isinstance(sub, dict):
        return sub
    return cfg


def resolve_tiktok_credentials(
    cfg: dict | None = None,
    workspace: Path | str | None = None,
) -> tuple[str, str, str]:
    """Resolve (client_key, client_secret, redirect_uri): env -> workspace/oauth_secrets.json -> config.json."""
    tcfg = _extract_block(cfg, "tiktok")
    stored = load_oauth_secrets(workspace).get("tiktok", {})
    client_key = (
        os.environ.get("TIKTOK_CLIENT_KEY", "").strip()
        or str(stored.get("client_key") or "").strip()
        or str(tcfg.get("client_key") or "").strip()
    )
    client_secret = (
        os.environ.get("TIKTOK_CLIENT_SECRET", "").strip()
        or str(stored.get("client_secret") or "").strip()
        or str(tcfg.get("client_secret") or "").strip()
    )
    redirect_uri = str(tcfg.get("redirect_uri") or DEFAULT_TIKTOK_REDIRECT_URI).strip()
    return client_key, client_secret, redirect_uri


def resolve_youtube_credentials(
    cfg: dict | None = None,
    workspace: Path | str | None = None,
) -> tuple[str, str, str]:
    """Resolve (client_id, client_secret, redirect_uri): env -> workspace/oauth_secrets.json -> config.json."""
    ycfg = _extract_block(cfg, "youtube")
    stored = load_oauth_secrets(workspace).get("youtube", {})
    client_id = (
        os.environ.get("YOUTUBE_CLIENT_ID", "").strip()
        or str(stored.get("client_id") or "").strip()
        or str(ycfg.get("client_id") or "").strip()
    )
    client_secret = (
        os.environ.get("YOUTUBE_CLIENT_SECRET", "").strip()
        or str(stored.get("client_secret") or "").strip()
        or str(ycfg.get("client_secret") or "").strip()
    )
    redirect_uri = str(ycfg.get("redirect_uri") or DEFAULT_YOUTUBE_REDIRECT_URI).strip()
    return client_id, client_secret, redirect_uri


def mask_hint(value: str | None) -> str:
    """Return a safe masked hint (never the raw secret), e.g. '••••a1b2'."""
    s = (value or "").strip()
    if not s:
        return ""
    if len(s) <= 4:
        return "••••"
    return f"••••{s[-4:]}"


def sanitize_error(text: str, secrets_to_mask: tuple[str, ...] = ()) -> str:
    """Redact literal secrets and common OAuth token/credential fields from error text."""
    cleaned = str(text or "").strip()
    for sec in secrets_to_mask:
        if sec:
            cleaned = cleaned.replace(sec, "[REDACTED]")
    cleaned = re.sub(
        r'(?i)"(access_token|refresh_token|client_secret|client_key)"\s*:\s*"[^"]*"',
        r'"\1":"[REDACTED]"',
        cleaned,
    )
    cleaned = re.sub(
        r"(?i)(access_token|refresh_token|client_secret|client_key|authorization|bearer)\s*[:=]\s*[^\s&\"',}]+",
        r"\1=[REDACTED]",
        cleaned,
    )
    return cleaned[:320]


def migrate_config_secrets(config_path: Path | str, workspace: Path | str | None = None) -> bool:
    """Safely migrate non-empty OAuth app secrets from config.json to workspace/oauth_secrets.json (0600).

    Merges without overwriting existing non-empty values in workspace/oauth_secrets.json, then clears
    only the 4 secret fields to "" in config.json while preserving every other key bit-for-bit.
    Returns True if any secret was migrated/cleared, False otherwise.
    """
    cfg_file = Path(config_path)
    raw = json.loads(cfg_file.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return False

    tcfg = raw.get("tiktok") if isinstance(raw.get("tiktok"), dict) else None
    ycfg = raw.get("youtube") if isinstance(raw.get("youtube"), dict) else None

    tt_key = str((tcfg or {}).get("client_key") or "").strip()
    tt_secret = str((tcfg or {}).get("client_secret") or "").strip()
    yt_id = str((ycfg or {}).get("client_id") or "").strip()
    yt_secret = str((ycfg or {}).get("client_secret") or "").strip()

    if not any((tt_key, tt_secret, yt_id, yt_secret)):
        return False

    ws = workspace
    if ws is None:
        ws_rel = str((raw.get("paths") or {}).get("workspace") or "workspace")
        ws_p = Path(ws_rel).expanduser()
        ws = ws_p if ws_p.is_absolute() else (cfg_file.resolve().parent / ws_p)

    existing = load_oauth_secrets(ws)
    save_oauth_secrets(
        ws,
        tiktok_client_key=tt_key if (tt_key and not existing["tiktok"]["client_key"]) else None,
        tiktok_client_secret=tt_secret if (tt_secret and not existing["tiktok"]["client_secret"]) else None,
        youtube_client_id=yt_id if (yt_id and not existing["youtube"]["client_id"]) else None,
        youtube_client_secret=yt_secret if (yt_secret and not existing["youtube"]["client_secret"]) else None,
    )

    if tcfg is not None:
        if "client_key" in tcfg:
            tcfg["client_key"] = ""
        if "client_secret" in tcfg:
            tcfg["client_secret"] = ""
    if ycfg is not None:
        if "client_id" in ycfg:
            ycfg["client_id"] = ""
        if "client_secret" in ycfg:
            ycfg["client_secret"] = ""

    cfg_file.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return True
