"""Step 5: TikTok Content Posting API v2 integration (OAuth 2.0 PKCE, chunked upload, scheduled posting).

Supports:
  - Desktop OAuth 2.0 + PKCE account linking with a temporary local HTTP callback listener
  - Automatic access_token / refresh_token rotation stored in workspace/tiktok_auth.json (mode 0600)
  - Direct Post (/v2/post/publish/video/init/) with generated title, description and hashtags, plus
    automatic SELF_ONLY fallback for unaudited TikTok developer sandbox apps
  - Inbox Draft upload (/v2/post/publish/inbox/video/init/)
  - Resumable interval scheduler (workspace/tiktok_queue.json) to publish clips every N minutes/hours
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import time
from urllib.parse import parse_qs, urlencode, urlparse
import webbrowser

import requests

from clip_finder import (
    compose_tiktok_caption,
    enrich_clip_social,
    load_segments,
    normalize_hashtags,
    read_clips,
)
from renderer import write_post_files

AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
REVOKE_URL = "https://open.tiktokapis.com/v2/oauth/revoke/"
USER_INFO_URL = "https://open.tiktokapis.com/v2/user/info/"
CREATOR_INFO_URL = "https://open.tiktokapis.com/v2/post/publish/creator_info/query/"
DIRECT_POST_INIT_URL = "https://open.tiktokapis.com/v2/post/publish/video/init/"
INBOX_INIT_URL = "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/"
PUBLISH_STATUS_URL = "https://open.tiktokapis.com/v2/post/publish/status/fetch/"

SCOPES = "user.info.basic,video.publish,video.upload"
PRIVACY_LEVELS = ("PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "SELF_ONLY")
POST_MODES = ("direct", "inbox")

AUTH_FILENAME = "tiktok_auth.json"
QUEUE_FILENAME = "tiktok_queue.json"

# Token/queue files are always anchored to the project folder, never to the current working directory, so the
# GUI (.desktop launcher) and the terminal CLI always read and write the exact same files.
PROJECT_ROOT = Path(__file__).resolve().parent

# RFC 7636 unreserved characters for the PKCE code_verifier (43-128 chars)
PKCE_VERIFIER_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
PKCE_VERIFIER_LENGTH = 64

DEFAULT_CHUNK_BYTES = 10_000_000  # 10 MB (TikTok requires 5 MB..64 MB per non-single chunk)
MAX_SINGLE_CHUNK_BYTES = 64_000_000
INTERVAL_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([a-zA-Z]*).*$")


@dataclass
class TikTokAccount:
    open_id: str
    username: str
    display_name: str
    scope: str
    expires_at: float
    refresh_expires_at: float
    privacy_options: list[str]
    max_duration_sec: int

    @property
    def label(self) -> str:
        if self.username:
            return f"@{self.username.lstrip('@')}"
        if self.display_name:
            return self.display_name
        return self.open_id[:12] or "connected"


@dataclass
class PostItem:
    index: int
    stem: str
    mp4_path: Path
    post_title: str
    description: str
    hashtags: list[str]
    caption: str


# ----------------------------------------------------------------------------- interval helpers
def parse_interval_minutes(value: str | int | float | None, default: float = 180.0) -> float:
    """Parse '0', '30m', '2h', '1.5h', '1d', '0m (Immediate)' or plain minutes -> float minutes >= 0."""
    if value is None:
        return max(0.0, float(default))
    if isinstance(value, (int, float)):
        if value < 0:
            raise ValueError("Publish interval cannot be negative")
        return float(value)
    raw = str(value).strip()
    if not raw:
        return max(0.0, float(default))
    if raw.lower() in ("immediate", "now", "none", "off"):
        return 0.0
    m = INTERVAL_RE.match(raw)
    if not m:
        raise ValueError(f"Invalid publish interval {value!r} (use e.g. '30m', '2h', '6h', '24h' or '0')")
    amount = float(m.group(1))
    unit = m.group(2).lower()
    if unit in ("", "m", "min", "mins", "minute", "minutes"):
        return amount
    if unit in ("h", "hr", "hrs", "hour", "hours", "ora", "ore"):
        return amount * 60.0
    if unit in ("d", "day", "days", "g", "giorni", "giorno"):
        return amount * 1440.0
    if unit in ("s", "sec", "secs", "second", "seconds"):
        return amount / 60.0
    raise ValueError(f"Unknown time unit in {value!r} (use m, h, or d)")


def format_interval(minutes: float) -> str:
    if minutes <= 0:
        return "immediately (no delay)"
    if minutes >= 60 and abs(minutes % 60) < 1e-6:
        hrs = int(round(minutes / 60))
        return f"every {hrs}h"
    if abs(minutes - round(minutes)) < 1e-6:
        return f"every {int(round(minutes))}m"
    return f"every {minutes:g}m"


def _fmt_countdown(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


# ----------------------------------------------------------------------------- auth storage & PKCE OAuth2
def _resolve_workspace(workspace: Path | str) -> Path:
    """Absolute workspace dir: relative paths are resolved against PROJECT_ROOT, never against the cwd."""
    ws = Path(workspace).expanduser()
    if not ws.is_absolute():
        ws = PROJECT_ROOT / ws
    return ws.resolve()


def auth_path(workspace: Path) -> Path:
    return _resolve_workspace(workspace) / AUTH_FILENAME


def queue_path(workspace: Path) -> Path:
    return _resolve_workspace(workspace) / QUEUE_FILENAME


def _write_private_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)


def load_auth(workspace: Path) -> dict | None:
    p = auth_path(workspace)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("access_token") else None
    except (OSError, ValueError):
        return None


def _pkce_pair() -> tuple[str, str]:
    """(code_verifier, code_challenge) for TikTok Login Kit for Desktop.

    TikTok Desktop expects code_challenge = lowercase HEX SHA-256 of the verifier (64 chars), NOT the
    base64url encoding from RFC 7636; code_challenge_method stays "S256".
    """
    verifier = "".join(secrets.choice(PKCE_VERIFIER_ALPHABET) for _ in range(PKCE_VERIFIER_LENGTH))
    challenge = hashlib.sha256(verifier.encode("utf-8")).hexdigest()
    return verifier, challenge


def _open_browser(url: str) -> None:
    try:
        if webbrowser.open(url, new=2):
            return
    except Exception:
        pass
    try:
        subprocess.Popen(
            ["xdg-open", url],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


def _require_credentials(tcfg: dict) -> tuple[str, str, str]:
    client_key = str(tcfg.get("client_key") or "").strip()
    client_secret = str(tcfg.get("client_secret") or "").strip()
    redirect_uri = str(tcfg.get("redirect_uri") or "http://127.0.0.1:8765/callback/").strip()
    if not client_key or not client_secret:
        raise RuntimeError(
            "TikTok API credentials are not configured yet.\n"
            "  1. Create an app at https://developers.tiktok.com/ with 'Login Kit' and 'Content Posting API'\n"
            "     (enable scopes: user.info.basic, video.publish, video.upload).\n"
            f"  2. Register the Redirect URI: {redirect_uri}\n"
            "  3. Set tiktok.client_key and tiktok.client_secret in config.json (or via the GUI 'TikTok Setup' button)."
        )
    return client_key, client_secret, redirect_uri


def _extract_api_error(data: dict, fallback: str) -> str:
    err = data.get("error")
    if isinstance(err, dict):
        code = err.get("code", "")
        if code and code != "ok":
            msg = err.get("message") or ""
            log_id = err.get("log_id") or ""
            suffix = f" (log_id={log_id})" if log_id else ""
            return f"{code}: {msg}{suffix}".strip(": ")
        return ""
    if isinstance(err, str) and err:
        desc = data.get("error_description") or data.get("message") or ""
        return f"{err}: {desc}".strip(": ")
    return fallback


def fetch_creator_info(access_token: str) -> dict:
    """Query /v2/post/publish/creator_info/query/ for creator username, allowed privacy levels and limits."""
    resp = requests.post(
        CREATOR_INFO_URL,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        },
        json={},
        timeout=20,
    )
    try:
        body = resp.json()
    except ValueError as exc:
        raise RuntimeError(f"TikTok creator_info returned invalid JSON (HTTP {resp.status_code})") from exc
    err = _extract_api_error(body, "" if resp.status_code == 200 else f"HTTP {resp.status_code}")
    if err:
        raise RuntimeError(f"TikTok creator_info error: {err}")
    return body.get("data") or {}


def fetch_user_info(access_token: str) -> dict:
    """Query /v2/user/info/ for open_id and display_name (requires user.info.basic)."""
    try:
        resp = requests.get(
            USER_INFO_URL,
            params={"fields": "open_id,display_name,avatar_url"},
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=15,
        )
        body = resp.json()
        if resp.status_code == 200 and not _extract_api_error(body, ""):
            return (body.get("data") or {}).get("user") or {}
    except (requests.RequestException, ValueError):
        pass
    return {}


def _account_from_auth(data: dict) -> TikTokAccount:
    return TikTokAccount(
        open_id=str(data.get("open_id") or ""),
        username=str(data.get("creator_username") or ""),
        display_name=str(data.get("creator_nickname") or data.get("display_name") or ""),
        scope=str(data.get("scope") or ""),
        expires_at=float(data.get("expires_at") or 0.0),
        refresh_expires_at=float(data.get("refresh_expires_at") or 0.0),
        privacy_options=list(data.get("privacy_level_options") or []),
        max_duration_sec=int(data.get("max_video_post_duration_sec") or 0),
    )


def refresh_access_token(workspace: Path, cfg: dict) -> dict:
    """Exchange refresh_token for a new access_token + rotated refresh_token."""
    saved = load_auth(workspace)
    if not saved or not saved.get("refresh_token"):
        raise RuntimeError("No TikTok refresh_token found — connect your TikTok account first (--tiktok-connect).")
    client_key, client_secret, _ = _require_credentials(cfg.get("tiktok", {}))
    resp = requests.post(
        TOKEN_URL,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_key": client_key,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
            "refresh_token": saved["refresh_token"],
        },
        timeout=25,
    )
    try:
        token_data = resp.json()
    except ValueError as exc:
        raise RuntimeError(f"TikTok token refresh returned non-JSON (HTTP {resp.status_code})") from exc
    if resp.status_code != 200 or "access_token" not in token_data:
        err = _extract_api_error(token_data, f"HTTP {resp.status_code}")
        raise RuntimeError(
            f"TikTok token refresh failed ({err}). The saved login is no longer valid: run "
            "`./venv/bin/python main.py --tiktok-connect` (or click 'Connect TikTok' in the GUI) to log in again."
        )

    now = time.time()
    saved.update(
        {
            "access_token": token_data["access_token"],
            "refresh_token": token_data.get("refresh_token", saved["refresh_token"]),
            "open_id": token_data.get("open_id", saved.get("open_id", "")),
            "scope": token_data.get("scope", saved.get("scope", "")),
            "expires_at": now + float(token_data.get("expires_in", 86400)),
            "refresh_expires_at": now + float(token_data.get("refresh_expires_in", 31536000)),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
    )
    _write_private_json(auth_path(workspace), saved)
    print("[tiktok] refreshed OAuth access token")
    return saved


def ensure_access_token(workspace: Path, cfg: dict) -> str:
    """Return a valid TikTok access_token, refreshing automatically if expiring within 5 minutes."""
    saved = load_auth(workspace)
    if not saved:
        raise RuntimeError(
            "No TikTok account connected yet. Run `--tiktok-connect` (or click 'TikTok Setup' in the GUI)."
        )
    now = time.time()
    if float(saved.get("expires_at") or 0.0) <= now + 300:
        refresh_exp = float(saved.get("refresh_expires_at") or 0.0)
        if not saved.get("refresh_token") or (refresh_exp > 0 and refresh_exp <= now):
            raise RuntimeError(
                "Your TikTok login has expired (the refresh token is no longer valid, they last ~365 days). Run "
                "`./venv/bin/python main.py --tiktok-connect` (or click 'Connect TikTok' in the GUI) to log in again."
            )
        saved = refresh_access_token(workspace, cfg)
    return str(saved["access_token"])


def preflight_publish(workspace: Path, cfg: dict, refresh: bool = True) -> TikTokAccount:
    """Fail fast before any heavy pipeline work: credentials set, account connected, login still valid.

    With refresh=True an expiring access token is refreshed now, so a dead refresh token is reported
    immediately instead of after download/transcribe/render. Raises RuntimeError with an actionable message.
    """
    _require_credentials(cfg.get("tiktok", {}))
    saved = load_auth(workspace)
    if not saved:
        raise RuntimeError(
            f"No TikTok account connected (no {AUTH_FILENAME} in {auth_path(workspace).parent}). Run "
            "`./venv/bin/python main.py --tiktok-connect` once (or click 'Connect TikTok' in the GUI), "
            "then start the pipeline again."
        )
    if refresh:
        ensure_access_token(workspace, cfg)
        saved = load_auth(workspace) or saved
    return _account_from_auth(saved)


def connect_account(workspace: Path, cfg: dict, timeout_seconds: int = 240) -> TikTokAccount:
    """Run local browser OAuth 2.0 + PKCE flow and store tokens in workspace/tiktok_auth.json."""
    tcfg = cfg.get("tiktok", {})
    client_key, client_secret, redirect_uri = _require_credentials(tcfg)

    parsed = urlparse(redirect_uri)
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost"):
        raise ValueError(
            f"tiktok.redirect_uri must be a local HTTP callback such as 'http://127.0.0.1:8765/callback/', "
            f"got {redirect_uri!r}"
        )
    bind_host = parsed.hostname
    bind_port = parsed.port or 8765
    expected_path = parsed.path or "/"

    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(24)
    result: dict[str, str] = {}

    class _CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            req = urlparse(self.path)
            if req.path.rstrip("/") != expected_path.rstrip("/"):
                self.send_response(404)
                self.end_headers()
                return
            params = parse_qs(req.query)
            if "error" in params:
                result["error"] = params["error"][0]
                result["error_description"] = params.get("error_description", [""])[0]
                ok = False
                headline = "TikTok Authorization Failed"
                detail = result["error_description"] or result["error"]
            elif params.get("state", [""])[0] != state:
                result["error"] = "state_mismatch"
                result["error_description"] = "OAuth state parameter mismatch."
                ok = False
                headline = "Security State Mismatch"
                detail = "Please close this tab and try connecting again from Auto-Clipper."
            elif "code" in params:
                result["code"] = params["code"][0]
                ok = True
                headline = "TikTok Account Connected"
                detail = "Authorization code received! You can close this tab and return to Auto-Clipper."
            else:
                result["error"] = "missing_code"
                result["error_description"] = "No authorization code found in callback."
                ok = False
                headline = "Missing Authorization Code"
                detail = "Please retry from Auto-Clipper."

            accent = "#34d399" if ok else "#f87171"
            html = (
                "<!doctype html><html><head><meta charset='utf-8'><title>Auto-Clipper TikTok Auth</title>"
                "<style>body{background:#0f1117;color:#f1f5f9;font-family:sans-serif;display:flex;"
                "align-items:center;justify-content:center;height:100vh;margin:0}"
                ".card{background:#171b24;border:1px solid #262c3a;border-radius:14px;padding:32px 40px;"
                "max-width:460px;text-align:center}"
                f"h2{{color:{accent};margin-top:0}}p{{color:#94a3b8;line-height:1.5}}</style></head>"
                f"<body><div class='card'><h2>{headline}</h2><p>{detail}</p></div></body></html>"
            ).encode("utf-8")
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    class _ReusableHTTPServer(HTTPServer):
        allow_reuse_address = True

    auth_params = {
        "client_key": client_key,
        "response_type": "code",
        "scope": SCOPES,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    url = f"{AUTH_URL}?{urlencode(auth_params)}"

    try:
        server = _ReusableHTTPServer((bind_host, bind_port), _CallbackHandler)
    except OSError as exc:
        raise RuntimeError(f"Could not start OAuth callback listener on {bind_host}:{bind_port} ({exc})") from exc

    server.timeout = 0.5
    print(f"[tiktok] listening for OAuth callback on {redirect_uri}")
    print(f"[tiktok] opening browser for TikTok login:\n         {url}")
    _open_browser(url)

    deadline = time.time() + timeout_seconds
    try:
        while not result and time.time() < deadline:
            server.handle_request()
    finally:
        server.server_close()

    if not result:
        raise RuntimeError(f"Timed out after {timeout_seconds}s waiting for TikTok authorization in the browser.")
    if "error" in result:
        raise RuntimeError(f"TikTok authorization failed: {result['error']} ({result.get('error_description', '')})")

    print("[tiktok] authorization code received, exchanging for access token...")
    resp = requests.post(
        TOKEN_URL,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_key": client_key,
            "client_secret": client_secret,
            "code": result["code"],
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
        timeout=25,
    )
    try:
        token_data = resp.json()
    except ValueError as exc:
        raise RuntimeError(f"TikTok token endpoint returned invalid JSON (HTTP {resp.status_code})") from exc
    if resp.status_code != 200 or "access_token" not in token_data:
        err = _extract_api_error(token_data, f"HTTP {resp.status_code}")
        raise RuntimeError(f"TikTok token exchange failed: {err}")

    now = time.time()
    access_token = token_data["access_token"]
    creator = {}
    try:
        creator = fetch_creator_info(access_token)
    except RuntimeError as exc:
        print(f"[tiktok] warning: could not query creator_info ({exc})")
    user = fetch_user_info(access_token)

    stored = {
        "access_token": access_token,
        "refresh_token": token_data.get("refresh_token", ""),
        "open_id": token_data.get("open_id") or user.get("open_id") or "",
        "scope": token_data.get("scope", SCOPES),
        "expires_at": now + float(token_data.get("expires_in", 86400)),
        "refresh_expires_at": now + float(token_data.get("refresh_expires_in", 31536000)),
        "creator_username": creator.get("creator_username", ""),
        "creator_nickname": creator.get("creator_nickname") or user.get("display_name") or "",
        "display_name": user.get("display_name", ""),
        "privacy_level_options": creator.get("privacy_level_options") or [],
        "max_video_post_duration_sec": creator.get("max_video_post_duration_sec") or 0,
        "connected_at": datetime.now().isoformat(timespec="seconds"),
    }
    _write_private_json(auth_path(workspace), stored)
    acc = _account_from_auth(stored)
    print(f"[tiktok] connected account {acc.label} (allowed privacy: {', '.join(acc.privacy_options) or 'n/a'})")
    return acc


def get_account_status(workspace: Path, cfg: dict, verify_remote: bool = False) -> TikTokAccount | None:
    """Return the locally stored (and optionally live-verified) TikTok account, or None if disconnected."""
    saved = load_auth(workspace)
    if not saved:
        return None
    if verify_remote:
        token = ensure_access_token(workspace, cfg)
        saved = load_auth(workspace) or saved
        try:
            creator = fetch_creator_info(token)
            saved["creator_username"] = creator.get("creator_username", saved.get("creator_username", ""))
            saved["creator_nickname"] = creator.get("creator_nickname", saved.get("creator_nickname", ""))
            saved["privacy_level_options"] = creator.get("privacy_level_options") or saved.get("privacy_level_options", [])
            saved["max_video_post_duration_sec"] = creator.get("max_video_post_duration_sec") or 0
            _write_private_json(auth_path(workspace), saved)
        except RuntimeError as exc:
            print(f"[tiktok] warning: live creator_info check failed ({exc})")
    return _account_from_auth(saved)


def disconnect_account(workspace: Path, cfg: dict) -> bool:
    """Revoke OAuth token if possible and delete workspace/tiktok_auth.json."""
    saved = load_auth(workspace)
    p = auth_path(workspace)
    if not saved:
        p.unlink(missing_ok=True)
        return False
    tcfg = cfg.get("tiktok", {})
    client_key = str(tcfg.get("client_key") or "").strip()
    client_secret = str(tcfg.get("client_secret") or "").strip()
    if client_key and client_secret and saved.get("access_token"):
        try:
            requests.post(
                REVOKE_URL,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data={
                    "client_key": client_key,
                    "client_secret": client_secret,
                    "token": saved["access_token"],
                },
                timeout=10,
            )
        except requests.RequestException:
            pass
    p.unlink(missing_ok=True)
    print("[tiktok] account disconnected and local tokens removed")
    return True


# ----------------------------------------------------------------------------- chunked video upload
def _chunk_plan(video_size: int) -> tuple[int, int]:
    """Return (chunk_size, total_chunk_count) obeying TikTok's 5 MB..64 MB chunk specification."""
    if video_size <= 0:
        raise ValueError("Video file is empty (0 bytes)")
    if video_size <= MAX_SINGLE_CHUNK_BYTES or video_size // DEFAULT_CHUNK_BYTES <= 1:
        return video_size, 1
    chunk_size = DEFAULT_CHUNK_BYTES
    total_chunks = video_size // chunk_size
    return chunk_size, total_chunks


def _upload_binary_chunks(upload_url: str, mp4_path: Path, video_size: int, chunk_size: int, total_chunks: int) -> None:
    with mp4_path.open("rb") as fh:
        for idx in range(total_chunks):
            start = idx * chunk_size
            end = video_size - 1 if idx == total_chunks - 1 else (start + chunk_size - 1)
            length = end - start + 1
            data = fh.read(length)
            if len(data) != length:
                raise RuntimeError(f"Unexpected EOF while reading {mp4_path.name} at byte {start}")
            headers = {
                "Content-Type": "video/mp4",
                "Content-Length": str(length),
                "Content-Range": f"bytes {start}-{end}/{video_size}",
            }
            pct = (end + 1) / video_size * 100.0
            print(f"\r[tiktok]   uploading chunk {idx + 1}/{total_chunks} ({pct:5.1f}%)", end="", flush=True)
            resp = requests.put(upload_url, headers=headers, data=data, timeout=300)
            if resp.status_code not in (200, 201, 206):
                raise RuntimeError(
                    f"TikTok chunk upload failed on chunk {idx + 1}/{total_chunks}: "
                    f"HTTP {resp.status_code} {resp.text[:240]}"
                )
    print()


def _poll_publish_status(access_token: str, publish_id: str, timeout_seconds: int = 180) -> str:
    """Poll /v2/post/publish/status/fetch/ until processing completes or fails."""
    deadline = time.time() + timeout_seconds
    last_status = "PROCESSING_UPLOAD"
    while time.time() < deadline:
        resp = requests.post(
            PUBLISH_STATUS_URL,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=UTF-8",
            },
            json={"publish_id": publish_id},
            timeout=20,
        )
        try:
            body = resp.json()
        except ValueError:
            body = {}
        err = _extract_api_error(body, "" if resp.status_code == 200 else f"HTTP {resp.status_code}")
        if err:
            raise RuntimeError(f"TikTok status check error: {err}")
        data = body.get("data") or {}
        last_status = str(data.get("status") or "PROCESSING_UPLOAD")
        print(f"\r[tiktok]   status: {last_status:<24}", end="", flush=True)
        if last_status in ("PUBLISH_COMPLETE", "SEND_TO_USER_INBOX"):
            print()
            return last_status
        if last_status == "FAILED":
            print()
            reason = data.get("fail_reason") or "unknown_reason"
            raise RuntimeError(f"TikTok rejected the video during processing (fail_reason={reason})")
        time.sleep(4.0)
    print()
    return last_status


def publish_single_video(
    workspace: Path,
    cfg: dict,
    item: PostItem,
    *,
    post_mode: str | None = None,
    privacy_level: str | None = None,
) -> tuple[str, str]:
    """Upload one rendered MP4 to TikTok via Direct Post or Inbox Draft; returns (publish_id, final_status)."""
    tcfg = cfg.get("tiktok", {})
    mode = (post_mode or str(tcfg.get("post_mode", "direct"))).strip().lower()
    if mode not in POST_MODES:
        raise ValueError(f"Invalid TikTok post_mode {mode!r} (expected {', '.join(POST_MODES)})")

    access_token = ensure_access_token(workspace, cfg)
    video_size = item.mp4_path.stat().st_size
    chunk_size, total_chunks = _chunk_plan(video_size)
    source_info = {
        "source": "FILE_UPLOAD",
        "video_size": video_size,
        "chunk_size": chunk_size,
        "total_chunk_count": total_chunks,
    }

    if mode == "inbox":
        init_url = INBOX_INIT_URL
        payload: dict = {"source_info": source_info}
    else:
        init_url = DIRECT_POST_INIT_URL
        creator = fetch_creator_info(access_token)
        allowed = list(creator.get("privacy_level_options") or [])
        wanted_privacy = (privacy_level or str(tcfg.get("privacy_level", "PUBLIC_TO_EVERYONE"))).strip().upper()
        fallback_self = bool(tcfg.get("auto_fallback_self_only", True))

        if allowed and wanted_privacy not in allowed:
            if fallback_self and "SELF_ONLY" in allowed:
                print(
                    f"[tiktok]   privacy {wanted_privacy} is not permitted for this app/account "
                    f"(allowed: {', '.join(allowed)}); falling back to SELF_ONLY"
                )
                wanted_privacy = "SELF_ONLY"
            else:
                raise RuntimeError(
                    f"Privacy level {wanted_privacy!r} is not allowed for this TikTok account "
                    f"(allowed: {', '.join(allowed)})"
                )

        post_info = {
            "title": item.caption,
            "privacy_level": wanted_privacy,
            "disable_comment": bool(tcfg.get("disable_comment", False) or creator.get("comment_disabled", False)),
            "disable_duet": bool(tcfg.get("disable_duet", False) or creator.get("duet_disabled", False)),
            "disable_stitch": bool(tcfg.get("disable_stitch", False) or creator.get("stitch_disabled", False)),
            "video_cover_timestamp_ms": 1000,
        }
        payload = {"post_info": post_info, "source_info": source_info}

    def _init_call(body_payload: dict) -> tuple[int, dict]:
        r = requests.post(
            init_url,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=UTF-8",
            },
            json=body_payload,
            timeout=30,
        )
        try:
            return r.status_code, r.json()
        except ValueError as exc:
            raise RuntimeError(f"TikTok publish init returned non-JSON (HTTP {r.status_code})") from exc

    status_code, resp_json = _init_call(payload)
    err = _extract_api_error(resp_json, "" if status_code == 200 else f"HTTP {status_code}")

    # Automatic sandbox fallback: unaudited TikTok developer apps can only direct-post with SELF_ONLY
    if (
        err
        and mode == "direct"
        and bool(tcfg.get("auto_fallback_self_only", True))
        and payload["post_info"]["privacy_level"] != "SELF_ONLY"
        and ("unaudited_client" in err or "privacy_level" in err)
    ):
        print("[tiktok]   unaudited TikTok app detected: retrying Direct Post with privacy_level=SELF_ONLY")
        payload["post_info"]["privacy_level"] = "SELF_ONLY"
        status_code, resp_json = _init_call(payload)
        err = _extract_api_error(resp_json, "" if status_code == 200 else f"HTTP {status_code}")

    if err:
        raise RuntimeError(f"TikTok publish init failed: {err}")

    data = resp_json.get("data") or {}
    publish_id = str(data.get("publish_id") or "")
    upload_url = str(data.get("upload_url") or "")
    if not publish_id or not upload_url:
        raise RuntimeError(f"TikTok publish init returned incomplete data: {resp_json}")

    _upload_binary_chunks(upload_url, item.mp4_path, video_size, chunk_size, total_chunks)
    final_status = _poll_publish_status(access_token, publish_id)
    return publish_id, final_status


# ----------------------------------------------------------------------------- post item collection & queue
def _post_item_from_mp4(index: int, mp4: Path, output: Path, tcfg: dict, lang: str) -> PostItem:
    stem = mp4.stem
    raw_title = re.sub(r"^(?:v\d+_[a-zA-Z0-9_-]+_)?\d+_", "", stem)
    clip: dict = {"title": raw_title, "hook": raw_title.replace("_", " ")}
    post_json = output / f"{stem}.post.json"
    if post_json.exists():
        try:
            clip.update(json.loads(post_json.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    enrich_clip_social(clip, clip.get("hook", ""), tcfg=tcfg, lang=lang)
    if not post_json.exists():
        write_post_files(output, stem, clip)
    return PostItem(
        index=index,
        stem=stem,
        mp4_path=mp4,
        post_title=clip["post_title"],
        description=clip["description"],
        hashtags=clip["hashtags"],
        caption=compose_tiktok_caption(clip),
    )


def _collect_workspace_items(
    video_ws: Path,
    output: Path,
    cfg: dict,
    *,
    only: set[int] | None,
    max_clips: int | None,
    lang: str,
    require_mp4: bool,
    stem_prefix: str = "",
) -> list[PostItem]:
    tcfg = cfg.get("tiktok", {})
    clean_prefix = stem_prefix.strip().strip("_")
    clips_path = video_ws / "clips.json"
    transcript_path = video_ws / "transcript.txt"
    segs = load_segments(transcript_path)
    clips = read_clips(
        clips_path, segs, cfg["clips"], None if only else max_clips, tcfg=tcfg, lang=lang
    )
    if only:
        missing = sorted(n for n in only if not 1 <= n <= len(clips))
        if missing:
            raise ValueError(f"--only refers to clip(s) {missing}, but clips.json has {len(clips)}")

    items: list[PostItem] = []
    for i, clip in enumerate(clips, 1):
        if only and i not in only:
            continue
        stem = f"{clean_prefix}_{i:02d}_{clip['title']}" if clean_prefix else f"{i:02d}_{clip['title']}"
        mp4 = output / f"{stem}.mp4"
        if not mp4.exists():
            pat = f"{clean_prefix}_*_{clip['title']}.mp4" if clean_prefix else f"*_{clip['title']}.mp4"
            alt = sorted(output.glob(pat))
            if alt:
                mp4 = alt[0]
                stem = mp4.stem
            elif require_mp4:
                print(f"[tiktok] skipping {stem}.mp4 (file not found in {output}/ — render it first)")
                continue
        post_json = output / f"{stem}.post.json"
        if post_json.exists():
            try:
                saved_meta = json.loads(post_json.read_text(encoding="utf-8"))
                if saved_meta.get("post_title"):
                    clip["post_title"] = saved_meta["post_title"]
                if saved_meta.get("description"):
                    clip["description"] = saved_meta["description"]
                if saved_meta.get("hashtags"):
                    clip["hashtags"] = normalize_hashtags(saved_meta["hashtags"], max_tags=12)
            except (OSError, ValueError):
                pass
        else:
            write_post_files(output, stem, clip)

        caption = compose_tiktok_caption(clip)
        items.append(
            PostItem(
                index=i,
                stem=stem,
                mp4_path=mp4,
                post_title=clip["post_title"],
                description=clip["description"],
                hashtags=clip["hashtags"],
                caption=caption,
            )
        )
    return items


def collect_post_items(
    workspace: Path,
    output: Path,
    cfg: dict,
    *,
    only: set[int] | None = None,
    max_clips: int | None = None,
    lang: str | None = None,
    require_mp4: bool = True,
    mp4_paths: list[Path] | None = None,
    batch_sources: list[tuple[Path, str]] | None = None,
) -> list[PostItem]:
    """Collect rendered MP4 clips in output/ paired with generated title, description and hashtags."""
    if require_mp4 and not output.exists():
        raise FileNotFoundError(f"{output} does not exist yet — run the 'render' step first")
    output.mkdir(parents=True, exist_ok=True)

    lang = lang or cfg.get("whisper", {}).get("language", "en")
    tcfg = cfg.get("tiktok", {})

    items: list[PostItem] = []
    if mp4_paths is not None:
        for i, mp4 in enumerate(mp4_paths, 1):
            if require_mp4 and not mp4.exists():
                print(f"[tiktok] skipping {mp4.name} (file not found in {output}/ — render it first)")
                continue
            items.append(_post_item_from_mp4(len(items) + 1, mp4, output, tcfg, lang))
    elif batch_sources is not None:
        for video_ws, prefix in batch_sources:
            clean_prefix = prefix.strip().strip("_")
            if (video_ws / "clips.json").exists() and (video_ws / "transcript.txt").exists():
                sub_items = _collect_workspace_items(
                    video_ws,
                    output,
                    cfg,
                    only=only,
                    max_clips=max_clips,
                    lang=lang,
                    require_mp4=require_mp4,
                    stem_prefix=clean_prefix,
                )
                items.extend(sub_items)
            elif clean_prefix:
                mp4_files = sorted(output.glob(f"{clean_prefix}_*.mp4"))
                if max_clips and not only:
                    mp4_files = mp4_files[:max_clips]
                for i, mp4 in enumerate(mp4_files, 1):
                    if only and i not in only:
                        continue
                    items.append(_post_item_from_mp4(i, mp4, output, tcfg, lang))
        for seq_idx, it in enumerate(items, 1):
            it.index = seq_idx
    elif (workspace / "clips.json").exists() and (workspace / "transcript.txt").exists():
        items = _collect_workspace_items(
            workspace,
            output,
            cfg,
            only=only,
            max_clips=max_clips,
            lang=lang,
            require_mp4=require_mp4,
            stem_prefix="",
        )
    else:
        # Fallback: scan rendered MP4s in output/ directly
        mp4_files = sorted(output.glob("*.mp4"))
        if max_clips and not only:
            mp4_files = mp4_files[:max_clips]
        for i, mp4 in enumerate(mp4_files, 1):
            if only and i not in only:
                continue
            items.append(_post_item_from_mp4(len(items) + 1, mp4, output, tcfg, lang))

    if not items:
        raise RuntimeError(f"No rendered .mp4 clips found in {output}/ to publish (run the 'render' step first).")
    return items


def _load_queue(workspace: Path) -> dict:
    p = queue_path(workspace)
    if not p.exists():
        return {"history": {}, "schedule": []}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("history", {})
            data.setdefault("schedule", [])
            return data
    except (OSError, ValueError):
        pass
    return {"history": {}, "schedule": []}


def _save_queue(workspace: Path, queue_data: dict) -> None:
    p = queue_path(workspace)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(queue_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _clip_signature(mp4_path: Path) -> str:
    st = mp4_path.stat()
    return f"{mp4_path.name}:{st.st_size}"


def publish_clips(
    workspace: Path,
    output: Path,
    cfg: dict,
    *,
    interval_minutes: float | None = None,
    only: set[int] | None = None,
    max_clips: int | None = None,
    post_mode: str | None = None,
    privacy_level: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    lang: str | None = None,
    mp4_paths: list[Path] | None = None,
    batch_sources: list[tuple[Path, str]] | None = None,
) -> tuple[list[str], list[str]]:
    """Publish or schedule rendered clips to TikTok at the chosen interval. Returns (published, failed)."""
    tcfg = cfg.get("tiktok", {})
    if interval_minutes is None:
        interval_minutes = parse_interval_minutes(tcfg.get("publish_interval_minutes", 180))
    interval_sec = max(0.0, float(interval_minutes) * 60.0)
    mode = (post_mode or str(tcfg.get("post_mode", "direct"))).strip().lower()

    items = collect_post_items(
        workspace,
        output,
        cfg,
        only=only,
        max_clips=max_clips,
        lang=lang,
        require_mp4=not dry_run,
        mp4_paths=mp4_paths,
        batch_sources=batch_sources,
    )
    qdata = _load_queue(workspace)
    history: dict = qdata["history"]

    pending: list[PostItem] = []
    for it in items:
        sig = _clip_signature(it.mp4_path) if it.mp4_path.exists() else f"{it.mp4_path.name}:pending"
        prev = history.get(sig)
        if prev and prev.get("status") in ("PUBLISH_COMPLETE", "SEND_TO_USER_INBOX") and not force:
            print(
                f"[tiktok] skipping {it.mp4_path.name}: already published on "
                f"{prev.get('published_at', 'earlier run')} (use --force to repost)"
            )
            continue
        pending.append(it)

    if not pending:
        print("[tiktok] all selected clips have already been published.")
        return [], []

    if not dry_run:
        acc = get_account_status(workspace, cfg, verify_remote=True)
        if acc is None:
            raise RuntimeError("No TikTok account connected — run `--tiktok-connect` first.")
        print(f"[tiktok] publishing {len(pending)} clip(s) to {acc.label} ({mode}, {format_interval(interval_minutes)})")
    else:
        print(f"[tiktok] DRY RUN — {len(pending)} clip(s) scheduled ({mode}, {format_interval(interval_minutes)}):")

    base_ts = time.time()
    schedule_entries = []
    for idx, it in enumerate(pending):
        sched_ts = base_ts + idx * interval_sec
        sched_iso = datetime.fromtimestamp(sched_ts).strftime("%Y-%m-%d %H:%M:%S")
        when_label = "NOW" if idx == 0 or interval_sec <= 0 else sched_iso
        print(f"\n        {idx + 1:02d}  [{when_label}]  {it.mp4_path.name}")
        print(f"            Title: {it.post_title}")
        print(f"            Desc:  {it.description}")
        print(f"            Tags:  {' '.join(it.hashtags)}")
        schedule_entries.append(
            {
                "file": it.mp4_path.name,
                "post_title": it.post_title,
                "description": it.description,
                "hashtags": it.hashtags,
                "scheduled_at": sched_iso,
                "scheduled_epoch": round(sched_ts, 2),
                "status": "dry_run" if dry_run else "scheduled",
            }
        )

    qdata["schedule"] = schedule_entries
    _save_queue(workspace, qdata)

    if dry_run:
        return [it.mp4_path.name for it in pending], []

    published: list[str] = []
    failed: list[str] = []

    for idx, it in enumerate(pending):
        target_ts = schedule_entries[idx]["scheduled_epoch"]
        while True:
            remaining = target_ts - time.time()
            if remaining <= 0:
                break
            target_clock = schedule_entries[idx]["scheduled_at"]
            print(
                f"\r[tiktok] next post ({idx + 1}/{len(pending)}: {it.mp4_path.name}) "
                f"in {_fmt_countdown(remaining)}  (at {target_clock})",
                end="",
                flush=True,
            )
            time.sleep(min(1.0, remaining))
        if idx > 0 and interval_sec > 0:
            print()

        print(f"\n[tiktok] posting {idx + 1}/{len(pending)}: {it.mp4_path.name}")
        print(f"[tiktok]   title: {it.post_title}")
        print(f"[tiktok]   tags:  {' '.join(it.hashtags)}")
        try:
            pub_id, final_status = publish_single_video(
                workspace, cfg, it, post_mode=mode, privacy_level=privacy_level
            )
            now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            sig = _clip_signature(it.mp4_path)
            history[sig] = {
                "file": it.mp4_path.name,
                "publish_id": pub_id,
                "status": final_status,
                "published_at": now_iso,
                "post_title": it.post_title,
            }
            schedule_entries[idx]["status"] = final_status
            schedule_entries[idx]["publish_id"] = pub_id
            schedule_entries[idx]["published_at"] = now_iso
            _save_queue(workspace, qdata)
            print(f"[tiktok]   published OK (publish_id={pub_id}, status={final_status})")
            published.append(it.mp4_path.name)

            # Respect TikTok's 6 requests/minute rate limit when posting back-to-back
            if interval_sec == 0 and idx + 1 < len(pending):
                time.sleep(11.0)
        except (RuntimeError, OSError, ValueError, requests.RequestException) as exc:
            print(f"[tiktok] FAILED {it.mp4_path.name}: {exc}")
            schedule_entries[idx]["status"] = "failed"
            schedule_entries[idx]["error"] = str(exc)
            _save_queue(workspace, qdata)
            failed.append(it.mp4_path.name)

    return published, failed
