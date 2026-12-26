"""Instagram Reels publisher via Meta Instagram Graph API + pure-Python S3/Cloudflare R2 SigV4 hosting bridge.

Uses only Python stdlib (`hmac`, `hashlib`, `urllib`, `datetime`, `json`, `secrets`) + `requests`.
Credentials (Instagram access token & optional S3/R2 keys) are stored strictly in
`workspace/instagram_auth.json` with 0600 permissions and are never printed to logs.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import time
import urllib.parse

import requests

from tiktok import PostItem

PROJECT_ROOT = Path(__file__).resolve().parent
AUTH_FILENAME = "instagram_auth.json"

GRAPH_BASE = "https://graph.facebook.com"
DEFAULT_API_VERSION = "v22.0"
HOSTING_MODES = ("none", "s3_r2", "public_url", "s3", "custom_url")
_HOSTING_MODE_ALIASES = {
    "s3": "s3_r2",
    "r2": "s3_r2",
    "s3_r2": "s3_r2",
    "custom_url": "public_url",
    "public_url": "public_url",
    "none": "none",
    "": "none",
}


def normalize_hosting_mode(raw: str | None) -> str:
    val = str(raw or "none").strip().lower()
    return _HOSTING_MODE_ALIASES.get(val, val)
MAX_CAPTION_CHARS = 2200
POLL_INTERVAL_SECONDS = 5.0
POLL_TIMEOUT_SECONDS = 300.0

DEFAULT_INSTAGRAM_CFG: dict = {
    "api_version": DEFAULT_API_VERSION,
    "share_to_feed": True,
    "hosting_mode": "none",
    "s3_endpoint": "",
    "s3_region": "auto",
    "s3_bucket": "",
    "public_base_url": "",
    "cleanup_after_publish": True,
    "publish_interval_minutes": 180,
}

_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


@dataclass
class InstagramAccount:
    ig_user_id: str
    username: str
    name: str
    token_expires_at: float
    hosting_mode: str

    @property
    def label(self) -> str:
        if self.username:
            return f"@{self.username.lstrip('@')}"
        if self.name:
            return self.name
        return self.ig_user_id or "configured"


# ----------------------------------------------------------------------------- config & private storage (0600)
def instagram_cfg(cfg: dict) -> dict:
    merged = dict(DEFAULT_INSTAGRAM_CFG)
    raw = cfg.get("instagram")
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
    """Load credentials from workspace/instagram_auth.json with optional environment variable overlays."""
    path = auth_path(workspace)
    data: dict = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data.update(raw)
        except (OSError, ValueError):
            pass

    env_overlays = {
        "ig_user_id": os.environ.get("INSTAGRAM_IG_USER_ID", "").strip(),
        "access_token": os.environ.get("INSTAGRAM_ACCESS_TOKEN", "").strip(),
        "app_id": os.environ.get("INSTAGRAM_APP_ID", "").strip(),
        "app_secret": os.environ.get("INSTAGRAM_APP_SECRET", "").strip(),
        "s3_access_key_id": os.environ.get("IG_S3_ACCESS_KEY_ID", "").strip(),
        "s3_secret_access_key": os.environ.get("IG_S3_SECRET_ACCESS_KEY", "").strip(),
    }
    for k, v in env_overlays.items():
        if v:
            data[k] = v
    return data if data else None


def save_credentials(
    workspace: Path,
    *,
    ig_user_id: str | None = None,
    access_token: str | None = None,
    username: str | None = None,
    name: str | None = None,
    app_id: str | None = None,
    app_secret: str | None = None,
    s3_access_key_id: str | None = None,
    s3_secret_access_key: str | None = None,
    token_expires_at: float | None = None,
) -> Path:
    """Merge and persist Instagram & S3/R2 secrets into workspace/instagram_auth.json (0600)."""
    path = auth_path(workspace)
    existing: dict = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, ValueError):
            existing = {}

    updates = {
        "ig_user_id": ig_user_id,
        "access_token": access_token,
        "username": username,
        "name": name,
        "app_id": app_id,
        "app_secret": app_secret,
        "s3_access_key_id": s3_access_key_id,
        "s3_secret_access_key": s3_secret_access_key,
    }
    for key, val in updates.items():
        if val is not None:
            clean = str(val).strip()
            if clean:
                existing[key] = clean
            else:
                existing.pop(key, None)
    if token_expires_at is not None:
        existing["token_expires_at"] = round(float(token_expires_at), 2)
    existing["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_private_json(path, existing)
    return path


def disconnect_account(workspace: Path) -> bool:
    path = auth_path(workspace)
    if path.exists():
        path.unlink(missing_ok=True)
        print("[instagram] Removed workspace/instagram_auth.json")
        return True
    return False


def _sanitize_error(text: str, secrets_to_mask: tuple[str, ...] = ()) -> str:
    cleaned = str(text or "").strip()
    for sec in secrets_to_mask:
        if sec:
            cleaned = cleaned.replace(sec, "[REDACTED]")
    cleaned = re.sub(
        r"(?i)(access_token|client_secret|authorization|bearer|signature)\s*[:=]\s*\S+",
        r"\1=[REDACTED]",
        cleaned,
    )
    return cleaned[:320]


def _extract_graph_error(resp: requests.Response, secret_tokens: tuple[str, ...] = ()) -> str:
    try:
        payload = resp.json()
        err = payload.get("error")
        if isinstance(err, dict):
            code = err.get("code", "")
            sub = err.get("error_subcode", "")
            msg = err.get("message", "")
            detail = f"{msg} (code={code}{f', subcode={sub}' if sub else ''})"
            return _sanitize_error(detail, secret_tokens)
    except ValueError:
        pass
    return _sanitize_error(resp.text, secret_tokens)


# ----------------------------------------------------------------------------- Graph API account & token helpers
def get_account_status(workspace: Path, cfg: dict, *, verify_remote: bool = False) -> InstagramAccount | None:
    icfg = instagram_cfg(cfg)
    auth = load_auth(workspace)
    if not auth or not auth.get("ig_user_id") or not auth.get("access_token"):
        return None

    ig_id = str(auth["ig_user_id"]).strip()
    token = str(auth["access_token"]).strip()
    username = str(auth.get("username") or "")
    name = str(auth.get("name") or "")

    if verify_remote:
        api_ver = str(icfg.get("api_version") or DEFAULT_API_VERSION).strip()
        url = f"{GRAPH_BASE}/{api_ver}/{urllib.parse.quote(ig_id)}"
        resp = requests.get(
            url,
            params={"fields": "id,username,name"},
            headers={"Authorization": f"Bearer {token}"},
            timeout=20,
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f"[instagram] Account verification failed (HTTP {resp.status_code}): "
                f"{_extract_graph_error(resp, (token,))}"
            )
        data = resp.json()
        username = str(data.get("username") or username)
        name = str(data.get("name") or name)
        if auth_path(workspace).exists():
            save_credentials(workspace, username=username, name=name)

    return InstagramAccount(
        ig_user_id=ig_id,
        username=username,
        name=name,
        token_expires_at=float(auth.get("token_expires_at") or 0.0),
        hosting_mode=normalize_hosting_mode(icfg.get("hosting_mode")),
    )


def exchange_long_lived_token(workspace: Path, cfg: dict) -> dict:
    """Exchange a short-lived Meta User Access Token for a ~60-day long-lived token."""
    icfg = instagram_cfg(cfg)
    auth = load_auth(workspace) or {}
    token = str(auth.get("access_token") or "").strip()
    app_id = str(auth.get("app_id") or "").strip()
    app_secret = str(auth.get("app_secret") or "").strip()
    if not (token and app_id and app_secret):
        raise RuntimeError(
            "[instagram] Long-lived token exchange requires access_token, app_id, and app_secret "
            "saved in workspace/instagram_auth.json"
        )

    api_ver = str(icfg.get("api_version") or DEFAULT_API_VERSION).strip()
    url = f"{GRAPH_BASE}/{api_ver}/oauth/access_token"
    resp = requests.get(
        url,
        params={
            "grant_type": "fb_exchange_token",
            "client_id": app_id,
            "client_secret": app_secret,
            "fb_exchange_token": token,
        },
        timeout=25,
    )
    if resp.status_code != 200:
        raise RuntimeError(
            f"[instagram] Token exchange failed (HTTP {resp.status_code}): "
            f"{_extract_graph_error(resp, (token, app_secret))}"
        )
    data = resp.json()
    new_tok = str(data.get("access_token") or "").strip()
    if not new_tok:
        raise RuntimeError("[instagram] Token exchange returned no access_token")
    expires_in = float(data.get("expires_in") or (60 * 86400))
    exp_at = time.time() + expires_in
    save_credentials(workspace, access_token=new_tok, token_expires_at=exp_at)
    return {"expires_in": expires_in, "expires_at": exp_at}


# ----------------------------------------------------------------------------- Pure-Python AWS SigV4 S3/R2 bridge
def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _file_sha256_hex(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def sign_aws_v4(
    method: str,
    url: str,
    *,
    region: str,
    access_key: str,
    secret_key: str,
    payload_sha256: str,
    service: str = "s3",
    extra_headers: dict[str, str] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, str]:
    """Compute AWS Signature Version 4 headers using pure Python stdlib (compatible with AWS S3 & Cloudflare R2)."""
    dt = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = dt.strftime("%Y%m%d")

    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc
    canonical_uri = urllib.parse.quote(parsed.path or "/", safe="/-_.~")

    query_items = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    query_items.sort(key=lambda kv: (kv[0], kv[1]))
    canonical_qs = "&".join(
        f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
        for k, v in query_items
    )

    headers_to_sign: dict[str, str] = {
        "host": host,
        "x-amz-content-sha256": payload_sha256,
        "x-amz-date": amz_date,
    }
    for k, v in (extra_headers or {}).items():
        headers_to_sign[k.strip().lower()] = " ".join(str(v).strip().split())

    sorted_keys = sorted(headers_to_sign.keys())
    canonical_headers = "".join(f"{k}:{headers_to_sign[k]}\n" for k in sorted_keys)
    signed_headers = ";".join(sorted_keys)

    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            canonical_qs,
            canonical_headers,
            signed_headers,
            payload_sha256,
        ]
    )
    req_hash = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, credential_scope, req_hash])

    k_date = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    out_headers = {
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_sha256,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }
    for k, v in (extra_headers or {}).items():
        out_headers[k] = str(v)
    return out_headers


def _s3_object_url(endpoint: str, bucket: str, object_key: str) -> str:
    ep = endpoint.strip().rstrip("/")
    bkt = bucket.strip().strip("/")
    key_q = urllib.parse.quote(object_key.lstrip("/"), safe="/-_.~")
    if ep.endswith(f"/{bkt}"):
        return f"{ep}/{key_q}"
    return f"{ep}/{urllib.parse.quote(bkt, safe='-_.~')}/{key_q}"


def _require_s3_config(icfg: dict, auth: dict) -> tuple[str, str, str, str, str, str]:
    endpoint = str(icfg.get("s3_endpoint") or "").strip().rstrip("/")
    region = str(icfg.get("s3_region") or "auto").strip() or "auto"
    bucket = str(icfg.get("s3_bucket") or "").strip().strip("/")
    public_base = str(icfg.get("public_base_url") or "").strip().rstrip("/")
    access_key = str(auth.get("s3_access_key_id") or "").strip()
    secret_key = str(auth.get("s3_secret_access_key") or "").strip()

    missing = [
        name
        for name, val in (
            ("instagram.s3_endpoint", endpoint),
            ("instagram.s3_bucket", bucket),
            ("s3_access_key_id (instagram_auth.json)", access_key),
            ("s3_secret_access_key (instagram_auth.json)", secret_key),
        )
        if not val
    ]
    if missing:
        raise RuntimeError(f"[instagram] S3/R2 hosting is missing: {', '.join(missing)}")
    if not endpoint.startswith("https://") and not endpoint.startswith("http://"):
        raise RuntimeError("[instagram] instagram.s3_endpoint must start with https://")
    return endpoint, region, bucket, public_base, access_key, secret_key


def s3_upload_file(mp4_path: Path, icfg: dict, auth: dict) -> tuple[str, str]:
    """Upload `mp4_path` to S3 or Cloudflare R2 using pure-Python SigV4 and return (public_https_url, object_key)."""
    endpoint, region, bucket, public_base, access_key, secret_key = _require_s3_config(icfg, auth)
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", mp4_path.name)
    day_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
    object_key = f"auto-clipper/{day_tag}/{secrets.token_hex(6)}_{safe_name}"

    put_url = _s3_object_url(endpoint, bucket, object_key)
    payload_hash = _file_sha256_hex(mp4_path)
    headers = sign_aws_v4(
        "PUT",
        put_url,
        region=region,
        access_key=access_key,
        secret_key=secret_key,
        payload_sha256=payload_hash,
        extra_headers={"Content-Type": "video/mp4"},
    )
    headers["Content-Length"] = str(mp4_path.stat().st_size)

    with mp4_path.open("rb") as fh:
        resp = requests.put(put_url, headers=headers, data=fh, timeout=300)
    if resp.status_code not in (200, 201, 204):
        raise RuntimeError(
            f"[instagram] S3/R2 temporary upload failed (HTTP {resp.status_code}): "
            f"{_sanitize_error(resp.text, (access_key, secret_key))}"
        )

    if public_base:
        public_url = f"{public_base}/{urllib.parse.quote(object_key, safe='/-_.~')}"
    else:
        public_url = put_url
    if not public_url.startswith("https://"):
        raise RuntimeError(
            "[instagram] Meta Graph API requires a public HTTPS video_url — set instagram.public_base_url to an https:// URL"
        )
    print(f"[instagram] Uploaded temporary Reels asset to S3/R2 ({object_key})")
    return public_url, object_key


def s3_delete_object(object_key: str, icfg: dict, auth: dict) -> bool:
    """Delete a temporary uploaded video object from S3/R2 after Instagram finishes ingesting."""
    try:
        endpoint, region, bucket, _, access_key, secret_key = _require_s3_config(icfg, auth)
    except RuntimeError:
        return False
    del_url = _s3_object_url(endpoint, bucket, object_key)
    headers = sign_aws_v4(
        "DELETE",
        del_url,
        region=region,
        access_key=access_key,
        secret_key=secret_key,
        payload_sha256=_EMPTY_SHA256,
    )
    try:
        resp = requests.delete(del_url, headers=headers, timeout=30)
        return resp.status_code in (200, 202, 204, 404)
    except requests.RequestException:
        return False


def resolve_public_video_url(mp4_path: Path, icfg: dict, auth: dict) -> tuple[str, str | None]:
    """Return (public_https_url, optional_s3_object_key_for_cleanup)."""
    mode = normalize_hosting_mode(icfg.get("hosting_mode"))
    if mode == "s3_r2":
        return s3_upload_file(mp4_path, icfg, auth)
    if mode == "public_url":
        base = str(icfg.get("public_base_url") or "").strip().rstrip("/")
        if not base.startswith("https://"):
            raise RuntimeError(
                "[instagram] hosting_mode='custom_url'/'public_url' requires instagram.public_base_url starting with https://"
            )
        return f"{base}/{urllib.parse.quote(mp4_path.name)}", None
    raise RuntimeError(
        "[instagram] Instagram Graph API requires a public HTTPS video URL to ingest Reels. "
        "Set instagram.hosting_mode to 's3_r2' / 's3' (recommended: Cloudflare R2 free tier or AWS S3) "
        "or 'public_url' / 'custom_url' (if output/ is served over HTTPS)."
    )


# ----------------------------------------------------------------------------- Reels formatting & Graph publishing
def format_reels_caption(item: PostItem) -> str:
    """Build a clean Instagram Reels caption (<= 2,200 chars)."""
    parts: list[str] = []
    title = " ".join((item.post_title or "").split()).strip()
    desc = " ".join((item.description or "").split()).strip()
    tags = [
        (t if str(t).startswith("#") else f"#{t}")
        for t in (item.hashtags or [])
        if str(t).strip()
    ]
    if title:
        parts.append(title)
    if desc and desc.lower() != title.lower():
        parts.append(desc)
    if tags:
        parts.append(" ".join(tags))
    caption = "\n\n".join(parts).strip() or item.caption or item.stem
    return caption[:MAX_CAPTION_CHARS].rstrip()


def _poll_container_ready(
    api_ver: str,
    creation_id: str,
    token: str,
    *,
    poll_interval: float = POLL_INTERVAL_SECONDS,
    poll_timeout: float = POLL_TIMEOUT_SECONDS,
) -> str:
    """Poll Instagram Graph container status until FINISHED (or raise on ERROR/EXPIRED/timeout)."""
    url = f"{GRAPH_BASE}/{api_ver}/{urllib.parse.quote(creation_id)}"
    deadline = time.time() + max(10.0, float(poll_timeout))
    last_status = "IN_PROGRESS"

    while True:
        resp = requests.get(
            url,
            params={"fields": "status_code,status"},
            headers={"Authorization": f"Bearer {token}"},
            timeout=25,
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f"[instagram] Container status check failed (HTTP {resp.status_code}): "
                f"{_extract_graph_error(resp, (token,))}"
            )
        data = resp.json()
        code = str(data.get("status_code") or "").upper()
        detail = str(data.get("status") or "")
        last_status = code or last_status

        if code == "FINISHED":
            return code
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"[instagram] Media container {code}: {detail or 'Meta could not process video_url'}")
        if time.time() >= deadline:
            raise RuntimeError(f"[instagram] Timed out waiting for Reels container (last status: {last_status})")
        time.sleep(max(0.1, float(poll_interval)))


def publish_single_video(
    workspace: Path,
    cfg: dict,
    item: PostItem,
    *,
    share_to_feed: bool | None = None,
    dry_run: bool = False,
    poll_interval: float = POLL_INTERVAL_SECONDS,
    poll_timeout: float = POLL_TIMEOUT_SECONDS,
) -> tuple[str, str]:
    """Publish one vertical clip as an Instagram Reel via Meta Graph API (with optional S3/R2 temporary host).

    Returns (media_id, 'PUBLISHED_INSTAGRAM').
    """
    icfg = instagram_cfg(cfg)
    mp4 = Path(item.mp4_path)
    if not mp4.is_file():
        raise FileNotFoundError(f"[instagram] Clip file not found: {mp4}")

    caption = format_reels_caption(item)
    want_feed = bool(icfg.get("share_to_feed", True)) if share_to_feed is None else bool(share_to_feed)
    hosting_mode = normalize_hosting_mode(icfg.get("hosting_mode"))

    if dry_run:
        print(
            f"[instagram] [dry-run] {mp4.name} | hosting={hosting_mode} | share_to_feed={want_feed} | "
            f"caption={caption.splitlines()[0][:72]!r}"
        )
        return ("dry_run_instagram_id", "PUBLISHED_INSTAGRAM")

    auth = load_auth(workspace)
    if not auth or not auth.get("ig_user_id") or not auth.get("access_token"):
        raise RuntimeError(
            "[instagram] Instagram account not configured. Save your IG Business/Creator User ID and "
            "Access Token in workspace/instagram_auth.json (via Multi-Platform Setup in GUI)."
        )

    ig_user_id = str(auth["ig_user_id"]).strip()
    token = str(auth["access_token"]).strip()
    api_ver = str(icfg.get("api_version") or DEFAULT_API_VERSION).strip()
    cleanup = bool(icfg.get("cleanup_after_publish", True))

    video_url, uploaded_key = resolve_public_video_url(mp4, icfg, auth)
    try:
        # Step 1: Create async REELS container
        create_url = f"{GRAPH_BASE}/{api_ver}/{urllib.parse.quote(ig_user_id)}/media"
        create_resp = requests.post(
            create_url,
            headers={"Authorization": f"Bearer {token}"},
            data={
                "media_type": "REELS",
                "video_url": video_url,
                "caption": caption,
                "share_to_feed": "true" if want_feed else "false",
            },
            timeout=40,
        )
        if create_resp.status_code not in (200, 201):
            raise RuntimeError(
                f"[instagram] Reels container creation failed (HTTP {create_resp.status_code}): "
                f"{_extract_graph_error(create_resp, (token,))}"
            )
        creation_id = str(create_resp.json().get("id") or "")
        if not creation_id:
            raise RuntimeError("[instagram] Reels container creation returned no container id")

        print(f"[instagram] Processing Reels container {creation_id} for {mp4.name}...")
        _poll_container_ready(
            api_ver,
            creation_id,
            token,
            poll_interval=poll_interval,
            poll_timeout=poll_timeout,
        )

        # Step 2: Publish container
        pub_url = f"{GRAPH_BASE}/{api_ver}/{urllib.parse.quote(ig_user_id)}/media_publish"
        pub_resp = requests.post(
            pub_url,
            headers={"Authorization": f"Bearer {token}"},
            data={"creation_id": creation_id},
            timeout=40,
        )
        if pub_resp.status_code not in (200, 201):
            raise RuntimeError(
                f"[instagram] Reels media_publish failed (HTTP {pub_resp.status_code}): "
                f"{_extract_graph_error(pub_resp, (token,))}"
            )
        media_id = str(pub_resp.json().get("id") or "")
        if not media_id:
            raise RuntimeError("[instagram] Reels media_publish returned no media id")
        print(f"[instagram] Published {mp4.name} as Instagram Reel (media_id={media_id})")
        return media_id, "PUBLISHED_INSTAGRAM"
    finally:
        if uploaded_key and cleanup:
            ok_del = s3_delete_object(uploaded_key, icfg, auth)
            if ok_del:
                print(f"[instagram] Cleaned up temporary S3/R2 object ({uploaded_key})")
            else:
                print(f"[instagram] warning: could not delete temporary S3/R2 object ({uploaded_key})")
