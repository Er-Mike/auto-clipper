"""YouTube Shorts publisher via YouTube Data API v3 (OAuth 2.0 + PKCE, resumable chunked upload, native publishAt).

Uses only Python stdlib + `requests` (zero google-api-python-client / google-auth bloat).
OAuth tokens are stored strictly in `workspace/youtube_auth.json` with 0600 permissions and are never printed.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import threading
import time
import urllib.parse
import webbrowser

import requests

import oauth_secrets
from tiktok import PostItem

OAUTH_SECRETS_FILENAME = oauth_secrets.SECRETS_FILENAME
oauth_secrets_path = oauth_secrets.secrets_path
load_oauth_secrets = oauth_secrets.load_oauth_secrets
save_oauth_secrets = oauth_secrets.save_oauth_secrets

PROJECT_ROOT = Path(__file__).resolve().parent
AUTH_FILENAME = "youtube_auth.json"

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"
UPLOAD_INIT_URL = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"

SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
)
PRIVACY_STATUSES = ("public", "unlisted", "private")
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8766/callback/"

# RFC 7636 PKCE verifier alphabet
_PKCE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
# YouTube resumable uploads require chunk sizes to be multiples of 256 KiB (8 MiB = 32 * 256 KiB)
CHUNK_BYTES = 8 * 1024 * 1024
MAX_TITLE_CHARS = 100
MAX_DESCRIPTION_CHARS = 5000
MAX_TAGS_TOTAL_CHARS = 450

DEFAULT_YOUTUBE_CFG: dict = {
    "client_id": "",
    "client_secret": "",
    "redirect_uri": DEFAULT_REDIRECT_URI,
    "privacy_status": "public",
    "category_id": "24",
    "made_for_kids": False,
    "append_shorts_tag": True,
    "use_native_schedule": True,
    "publish_interval_minutes": 180,
}


@dataclass
class YouTubeAccount:
    channel_id: str
    title: str
    handle: str
    scope: str
    expires_at: float

    @property
    def label(self) -> str:
        if self.handle:
            return f"@{self.handle.lstrip('@')}"
        if self.title:
            return self.title
        return self.channel_id[:16] or "connected"


# ----------------------------------------------------------------------------- config & private storage (0600)
def youtube_cfg(cfg: dict) -> dict:
    merged = dict(DEFAULT_YOUTUBE_CFG)
    raw = cfg.get("youtube")
    if isinstance(raw, dict):
        merged.update(raw)
    return merged


def _resolve_root_workspace(workspace: Path) -> Path:
    ws = Path(workspace).expanduser()
    ws = ws if ws.is_absolute() else (PROJECT_ROOT / ws)
    if ws.parent.name == "batch" and ws.parent.parent.exists():
        return ws.parent.parent
    return ws


def auth_path(workspace: Path) -> Path:
    return _resolve_root_workspace(workspace) / AUTH_FILENAME


def _write_private_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
    finally:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def load_auth(workspace: Path) -> dict | None:
    path = auth_path(workspace)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except (OSError, ValueError):
        return None


_sanitize_error = oauth_secrets.sanitize_error
resolve_youtube_credentials = oauth_secrets.resolve_youtube_credentials


def _require_client_creds(cfg: dict, workspace: Path | str | None = None) -> tuple[str, str, str]:
    client_id, client_secret, redirect_uri = resolve_youtube_credentials(cfg, workspace=workspace)
    if not client_id:
        raise RuntimeError(
            f"[youtube] Missing YouTube OAuth Client ID (set YOUTUBE_CLIENT_ID env var or save in "
            f"workspace/{OAUTH_SECRETS_FILENAME} via GUI Publish -> YouTube Shorts). "
            "Create a Google Cloud OAuth 2.0 Client ID (Desktop or Web app with redirect URI "
            f"{DEFAULT_REDIRECT_URI}) and enable YouTube Data API v3."
        )
    return client_id, client_secret, redirect_uri


def _pkce_pair() -> tuple[str, str]:
    verifier = "".join(secrets.choice(_PKCE_ALPHABET) for _ in range(64))
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _open_browser(url: str) -> None:
    try:
        if webbrowser.open(url):
            return
    except Exception:
        pass
    try:
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


class _ReusableHTTPServer(HTTPServer):
    allow_reuse_address = True


# ----------------------------------------------------------------------------- OAuth 2.0 + PKCE & account status
def fetch_channel_info(access_token: str, timeout: float = 15.0) -> dict:
    """Fetch authenticated user's YouTube channel snippet (id, title, customUrl/handle)."""
    resp = requests.get(
        CHANNELS_URL,
        params={"part": "snippet", "mine": "true"},
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=timeout,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"[youtube] channels query failed (HTTP {resp.status_code}): {_sanitize_error(resp.text, (access_token,))}")
    items = resp.json().get("items") or []
    if not items:
        return {"channel_id": "", "title": "", "handle": ""}
    ch = items[0]
    snip = ch.get("snippet") or {}
    return {
        "channel_id": str(ch.get("id") or ""),
        "title": str(snip.get("title") or ""),
        "handle": str(snip.get("customUrl") or "").lstrip("@"),
    }


def _account_from_auth(auth: dict) -> YouTubeAccount:
    return YouTubeAccount(
        channel_id=str(auth.get("channel_id") or ""),
        title=str(auth.get("channel_title") or ""),
        handle=str(auth.get("channel_handle") or ""),
        scope=str(auth.get("scope") or ""),
        expires_at=float(auth.get("expires_at") or 0.0),
    )


def connect_account(
    workspace: Path,
    cfg: dict,
    *,
    open_browser: bool = True,
    timeout: float = 180.0,
) -> YouTubeAccount:
    """Connect a YouTube channel via OAuth 2.0 + PKCE on local callback server and save workspace/youtube_auth.json (0600)."""
    client_id, client_secret, redirect_uri = _require_client_creds(cfg, workspace=workspace)
    parsed = urllib.parse.urlparse(redirect_uri)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8766
    expected_path = parsed.path or "/callback/"

    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(24)

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    auth_url = f"{AUTH_URL}?{urllib.parse.urlencode(params)}"

    result: dict[str, str] = {}
    done_evt = threading.Event()

    class _CallbackHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args) -> None:
            return

        def do_GET(self) -> None:
            req = urllib.parse.urlparse(self.path)
            if req.path.rstrip("/") != expected_path.rstrip("/"):
                self.send_response(404)
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(req.query)
            if "error" in qs:
                result["error"] = qs["error"][0]
                body = "<h2>YouTube authorization failed.</h2><p>You can close this tab.</p>"
            elif qs.get("state", [""])[0] != state:
                result["error"] = "OAuth state mismatch (CSRF protection)"
                body = "<h2>Invalid OAuth state.</h2><p>Please retry from Auto-Clipper.</p>"
            elif "code" in qs:
                result["code"] = qs["code"][0]
                body = "<h2>YouTube connected!</h2><p>You can close this browser tab and return to Auto-Clipper.</p>"
            else:
                result["error"] = "Missing authorization code"
                body = "<h2>Missing authorization code.</h2>"

            raw = f"<!doctype html><html><body style='font-family:sans-serif;padding:32px'>{body}</body></html>".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            done_evt.set()

    server = _ReusableHTTPServer((host, port), _CallbackHandler)
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    try:
        print(f"[youtube] Opening browser for YouTube OAuth 2.0 + PKCE (callback: {redirect_uri})")
        print(f"[youtube] If the browser did not open, visit:\n{auth_url}")
        if open_browser:
            _open_browser(auth_url)
        if not done_evt.wait(timeout=timeout):
            raise RuntimeError(f"[youtube] OAuth authorization timed out after {int(timeout)}s")
    finally:
        server.shutdown()
        server.server_close()

    if "error" in result:
        raise RuntimeError(f"[youtube] OAuth error: {result['error']}")
    code = result.get("code", "")
    if not code:
        raise RuntimeError("[youtube] OAuth callback returned no authorization code")

    token_payload = {
        "client_id": client_id,
        "code": code,
        "code_verifier": verifier,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    }
    if client_secret:
        token_payload["client_secret"] = client_secret

    try:
        resp = requests.post(TOKEN_URL, data=token_payload, timeout=25)
    except requests.RequestException as exc:
        raise RuntimeError(
            f"[youtube] Token exchange network error: {_sanitize_error(str(exc), (client_id, client_secret, code))}"
        ) from exc
    if resp.status_code != 200:
        raise RuntimeError(
            f"[youtube] Token exchange failed (HTTP {resp.status_code}): "
            f"{_sanitize_error(resp.text, (client_id, client_secret, code))}"
        )
    tok = resp.json()
    access_token = str(tok.get("access_token") or "")
    if not access_token:
        raise RuntimeError("[youtube] Token exchange returned no access_token")

    now = time.time()
    expires_in = float(tok.get("expires_in") or 3600)
    prev = load_auth(workspace) or {}
    refresh_token = str(tok.get("refresh_token") or prev.get("refresh_token") or "")

    ch_info = {"channel_id": "", "title": "", "handle": ""}
    try:
        ch_info = fetch_channel_info(access_token)
    except Exception:
        pass

    stored = {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": str(tok.get("token_type") or "Bearer"),
        "scope": str(tok.get("scope") or " ".join(SCOPES)),
        "expires_at": round(now + expires_in, 2),
        "channel_id": ch_info["channel_id"],
        "channel_title": ch_info["title"],
        "channel_handle": ch_info["handle"],
        "connected_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _write_private_json(auth_path(workspace), stored)
    acc = _account_from_auth(stored)
    print(f"[youtube] Connected channel: {acc.label} (tokens saved to {auth_path(workspace)} with 0600)")
    return acc


def refresh_access_token(workspace: Path, cfg: dict) -> dict:
    """Refresh YouTube OAuth access token using stored refresh_token."""
    auth = load_auth(workspace)
    if not auth or not auth.get("refresh_token"):
        raise RuntimeError("[youtube] Not connected or missing refresh_token (run --youtube-connect)")

    client_id, client_secret, _ = _require_client_creds(cfg, workspace=workspace)
    payload = {
        "client_id": client_id,
        "refresh_token": str(auth["refresh_token"]),
        "grant_type": "refresh_token",
    }
    if client_secret:
        payload["client_secret"] = client_secret

    try:
        resp = requests.post(TOKEN_URL, data=payload, timeout=25)
    except requests.RequestException as exc:
        raise RuntimeError(
            f"[youtube] Token refresh network error: "
            f"{_sanitize_error(str(exc), (client_id, client_secret, str(auth['refresh_token'])))}"
        ) from exc
    if resp.status_code != 200:
        raise RuntimeError(
            f"[youtube] Token refresh failed (HTTP {resp.status_code}): "
            f"{_sanitize_error(resp.text, (client_id, client_secret, str(auth['refresh_token'])))}"
        )
    tok = resp.json()
    new_access = str(tok.get("access_token") or "")
    if not new_access:
        raise RuntimeError("[youtube] Token refresh returned no access_token")

    auth = dict(auth)
    auth["access_token"] = new_access
    if tok.get("refresh_token"):
        auth["refresh_token"] = str(tok["refresh_token"])
    auth["expires_at"] = round(time.time() + float(tok.get("expires_in") or 3600), 2)
    if tok.get("scope"):
        auth["scope"] = str(tok["scope"])
    _write_private_json(auth_path(workspace), auth)
    return auth


def ensure_access_token(workspace: Path, cfg: dict, *, force_refresh: bool = False) -> tuple[str, dict]:
    auth = load_auth(workspace)
    if not auth or not auth.get("access_token"):
        raise RuntimeError("[youtube] Not connected (run --youtube-connect first)")
    exp = float(auth.get("expires_at") or 0.0)
    if force_refresh or time.time() >= exp - 120.0:
        if auth.get("refresh_token"):
            auth = refresh_access_token(workspace, cfg)
        elif force_refresh:
            raise RuntimeError("[youtube] Access token expired and no refresh_token is stored (re-run --youtube-connect)")
    return str(auth["access_token"]), auth


def get_account_status(workspace: Path, cfg: dict, *, verify_remote: bool = False) -> YouTubeAccount | None:
    auth = load_auth(workspace)
    if not auth or not auth.get("access_token"):
        return None
    if verify_remote:
        token, auth = ensure_access_token(workspace, cfg)
        info = fetch_channel_info(token)
        if info["channel_id"]:
            auth = dict(auth)
            auth["channel_id"] = info["channel_id"]
            auth["channel_title"] = info["title"]
            auth["channel_handle"] = info["handle"]
            _write_private_json(auth_path(workspace), auth)
    return _account_from_auth(auth)


def disconnect_account(workspace: Path, cfg: dict) -> bool:
    """Revoke YouTube token (best-effort) and remove workspace/youtube_auth.json."""
    _ = cfg
    path = auth_path(workspace)
    auth = load_auth(workspace)
    if auth:
        tok = str(auth.get("refresh_token") or auth.get("access_token") or "")
        if tok:
            try:
                requests.post(REVOKE_URL, params={"token": tok}, timeout=10)
            except requests.RequestException:
                pass
    if path.exists():
        path.unlink(missing_ok=True)
        print("[youtube] Disconnected YouTube account and removed workspace/youtube_auth.json")
        return True
    return False


# ----------------------------------------------------------------------------- Shorts metadata & resumable upload
def format_shorts_metadata(item: PostItem, ycfg: dict) -> tuple[str, str, list[str]]:
    """Format (title <= 100 chars, description <= 5000 chars, tags list) compliant with YouTube Shorts."""
    append_shorts = bool(ycfg.get("append_shorts_tag", True))
    raw_title = " ".join((item.post_title or item.stem).split()).strip() or "Short Clip"
    has_shorts_in_title = "#shorts" in raw_title.lower()

    if append_shorts and not has_shorts_in_title:
        suffix = " #Shorts"
        if len(raw_title) + len(suffix) <= MAX_TITLE_CHARS:
            title = f"{raw_title}{suffix}"
        else:
            title = raw_title[: MAX_TITLE_CHARS - len(suffix) - 1].rstrip() + "…" + suffix
    else:
        title = raw_title[:MAX_TITLE_CHARS].rstrip()

    desc_parts: list[str] = []
    clean_desc = " ".join((item.description or "").split()).strip()
    if clean_desc:
        desc_parts.append(clean_desc)

    tags_clean: list[str] = []
    seen_low: set[str] = set()
    for raw_tag in item.hashtags or []:
        t = str(raw_tag).strip()
        if not t:
            continue
        if not t.startswith("#"):
            t = f"#{t}"
        low = t.lower()
        if low not in seen_low:
            seen_low.add(low)
            tags_clean.append(t)
    if append_shorts and "#shorts" not in seen_low:
        tags_clean.insert(0, "#Shorts")
        seen_low.add("#shorts")

    if tags_clean:
        desc_parts.append(" ".join(tags_clean))
    description = "\n\n".join(desc_parts)[:MAX_DESCRIPTION_CHARS].strip()

    # YouTube snippet.tags are plain words without '#'
    snippet_tags: list[str] = []
    total_chars = 0
    for ht in tags_clean:
        word = ht.lstrip("#").strip()
        if not word:
            continue
        if total_chars + len(word) + 1 > MAX_TAGS_TOTAL_CHARS:
            break
        snippet_tags.append(word)
        total_chars += len(word) + 1

    return title, description, snippet_tags


def _format_rfc3339_utc(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def publish_single_video(
    workspace: Path,
    cfg: dict,
    item: PostItem,
    *,
    privacy_status: str | None = None,
    publish_at_epoch: float | None = None,
    dry_run: bool = False,
) -> tuple[str, str]:
    """Upload one vertical clip to YouTube Shorts via resumable chunked upload.

    Returns (video_id, status_str) where status_str is 'PUBLISHED_YOUTUBE' or 'SCHEDULED_YOUTUBE'.
    """
    ycfg = youtube_cfg(cfg)
    mp4 = Path(item.mp4_path)
    if not mp4.is_file():
        raise FileNotFoundError(f"[youtube] Clip file not found: {mp4}")

    title, description, snippet_tags = format_shorts_metadata(item, ycfg)
    privacy = str(privacy_status or ycfg.get("privacy_status") or "public").strip().lower()
    if privacy not in PRIVACY_STATUSES:
        raise ValueError(f"[youtube] Invalid privacy_status {privacy!r} (use {', '.join(PRIVACY_STATUSES)})")

    use_native = bool(ycfg.get("use_native_schedule", True))
    publish_at_iso: str | None = None
    if publish_at_epoch is not None and use_native and publish_at_epoch > time.time() + 60.0:
        publish_at_iso = _format_rfc3339_utc(publish_at_epoch)
        # YouTube Data API v3 requires privacyStatus='private' whenever publishAt is supplied
        privacy = "private"

    if dry_run:
        sched_note = f", publishAt={publish_at_iso}" if publish_at_iso else ""
        print(f"[youtube] [dry-run] {mp4.name} | title={title!r} | privacy={privacy}{sched_note}")
        return ("dry_run_youtube_id", "SCHEDULED_YOUTUBE" if publish_at_iso else "PUBLISHED_YOUTUBE")

    token, _ = ensure_access_token(workspace, cfg)
    file_size = mp4.stat().st_size
    if file_size <= 0:
        raise RuntimeError(f"[youtube] Clip file is empty: {mp4}")

    body: dict = {
        "snippet": {
            "title": title,
            "description": description,
            "categoryId": str(ycfg.get("category_id") or "24"),
            "tags": snippet_tags,
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": bool(ycfg.get("made_for_kids", False)),
        },
    }
    if publish_at_iso:
        body["status"]["publishAt"] = publish_at_iso

    init_headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json; charset=UTF-8",
        "X-Upload-Content-Length": str(file_size),
        "X-Upload-Content-Type": "video/mp4",
    }
    init_resp = requests.post(UPLOAD_INIT_URL, headers=init_headers, json=body, timeout=30)
    if init_resp.status_code == 401:
        token, _ = ensure_access_token(workspace, cfg, force_refresh=True)
        init_headers["Authorization"] = f"Bearer {token}"
        init_resp = requests.post(UPLOAD_INIT_URL, headers=init_headers, json=body, timeout=30)

    if init_resp.status_code not in (200, 201):
        raise RuntimeError(
            f"[youtube] Resumable upload init failed (HTTP {init_resp.status_code}): "
            f"{_sanitize_error(init_resp.text, (token,))}"
        )

    session_uri = init_resp.headers.get("Location") or init_resp.headers.get("location")
    if not session_uri:
        raise RuntimeError("[youtube] Resumable upload init response missing Location header")

    # Resumable chunked binary upload
    sent = 0
    final_data: dict | None = None
    with mp4.open("rb") as fh:
        while sent < file_size:
            chunk = fh.read(CHUNK_BYTES)
            if not chunk:
                break
            end_byte = sent + len(chunk) - 1
            put_headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "video/mp4",
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {sent}-{end_byte}/{file_size}",
            }

            resp = None
            for attempt in range(1, 4):
                try:
                    resp = requests.put(session_uri, headers=put_headers, data=chunk, timeout=180)
                except (requests.Timeout, requests.ConnectionError) as exc:
                    if attempt < 3:
                        time.sleep(2.0 * attempt)
                        continue
                    raise RuntimeError(f"[youtube] Chunk upload network error: {_sanitize_error(str(exc), (token,))}") from exc
                if resp.status_code in (500, 502, 503, 504) and attempt < 3:
                    time.sleep(2.0 * attempt)
                    continue
                break

            assert resp is not None
            if resp.status_code in (200, 201):
                final_data = resp.json()
                sent = end_byte + 1
                break
            if resp.status_code == 308:
                sent = end_byte + 1
                pct = int(round((sent / file_size) * 100))
                print(f"\r[youtube] uploading {mp4.name}: {pct}%", end="", flush=True)
                continue
            raise RuntimeError(
                f"[youtube] Chunk upload failed (HTTP {resp.status_code}): "
                f"{_sanitize_error(resp.text, (token,))}"
            )
    if file_size > CHUNK_BYTES:
        print()

    if not final_data or not final_data.get("id"):
        raise RuntimeError("[youtube] Upload completed without returning a video ID")

    video_id = str(final_data["id"])
    status_str = "SCHEDULED_YOUTUBE" if publish_at_iso else "PUBLISHED_YOUTUBE"
    sched_info = f" (scheduled for {publish_at_iso})" if publish_at_iso else ""
    print(f"[youtube] Published {mp4.name} -> https://youtube.com/shorts/{video_id}{sched_info}")
    return video_id, status_str
