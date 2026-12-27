"""Automated public publishing via the Buffer GraphQL API + tus 1.0.0 direct video upload.

Enables direct public TikTok (and other Buffer-connected channel) publishing without
TikTok Sandbox SELF_ONLY restrictions. Uses only Python stdlib + `requests`.

Secrets hygiene:
  - The Buffer API key is read from the `BUFFER_API_KEY` environment variable first,
    then from root `workspace/buffer_auth.json` (mode 0600, resolved even when invoked
    from `workspace/batch/<id>/`).
  - The API key is never written to `config.json` and never printed in logs or errors.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Iterable
import urllib.parse

import requests

PROJECT_ROOT = Path(__file__).resolve().parent
AUTH_FILENAME = "buffer_auth.json"
ENV_API_KEY = "BUFFER_API_KEY"

DEFAULT_API_URL = "https://api.buffer.com"
DEFAULT_UPLOAD_URL = "https://uploads.buffer.com/uploads"

POST_MODES = ("shareNow", "addToQueue", "customScheduled")
SCHEDULING_TYPES = ("automatic", "notification")

SINGLE_UPLOAD_MAX_BYTES = 100 * 1024 * 1024  # 100 MiB single-request tus limit
TUS_CHUNK_BYTES = 50 * 1024 * 1024           # 50 MiB PATCH chunk size for >100 MiB files
MAX_CAPTION_CHARS = 2200                     # TikTok caption limit
DEFAULT_TIMEOUT_SECONDS = 180
DEFAULT_GRAPHQL_RETRIES = 3

DEFAULT_BUFFER_CFG: dict[str, Any] = {
    "enabled": False,
    "api_url": DEFAULT_API_URL,
    "upload_url": DEFAULT_UPLOAD_URL,
    "organization_id": "",
    "channel_id": "",
    "post_mode": "shareNow",
    "scheduling_type": "automatic",
    "include_hashtags": True,
    "thumbnail_offset_ms": 1000,
    "timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
}

# ----------------------------------------------------------------------------- GraphQL operations
QUERY_ORGANIZATIONS = """
query {
  account {
    id
    organizations {
      id
      name
    }
  }
}
""".strip()

QUERY_CHANNELS = """
query GetChannels($orgId: OrganizationId!) {
  channels(input: { organizationId: $orgId }) {
    id
    name
    displayName
    service
    isLocked
    isDisconnected
    isQueuePaused
  }
}
""".strip()

MUTATION_CREATE_POST = """
mutation CreatePost($input: CreatePostInput!) {
  createPost(input: $input) {
    ... on PostActionSuccess {
      post {
        id
        text
        dueAt
      }
    }
    ... on MutationError {
      message
    }
  }
}
""".strip()


@dataclass
class BufferPublishResult:
    ok: bool
    post_id: str = ""
    asset_id: str = ""
    status: str = ""
    channel_id: str = ""
    organization_id: str = ""
    mode: str = ""
    due_at: str = ""
    caption: str = ""
    file: str = ""
    dry_run: bool = False
    error: str = ""


# ----------------------------------------------------------------------------- config & private auth storage (0600)
def buffer_cfg(cfg: dict[str, Any] | None) -> dict[str, Any]:
    """Return merged Buffer config reading all keys with safe defaults."""
    merged = dict(DEFAULT_BUFFER_CFG)
    if isinstance(cfg, dict):
        raw = cfg.get("buffer")
        if isinstance(raw, dict):
            merged.update(raw)
    return merged


def _resolve_root_workspace(workspace: Path | str | None = None) -> Path:
    """Resolve root workspace dir, unwrapping workspace/batch/<id> slots."""
    ws = (PROJECT_ROOT / "workspace") if workspace is None else Path(workspace).expanduser()
    if not ws.is_absolute():
        ws = PROJECT_ROOT / ws
    ws = ws.resolve()
    if ws.parent.name == "batch" and ws.parent.parent.exists():
        return ws.parent.parent
    return ws


def auth_path(workspace: Path | str | None = None) -> Path:
    """Return path to root workspace/buffer_auth.json (permissions 0600)."""
    return _resolve_root_workspace(workspace) / AUTH_FILENAME


def _write_private_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write JSON with 0600 permissions so the API key is never world-readable."""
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


def load_api_key(workspace: Path) -> str:
    """Load Buffer API key: BUFFER_API_KEY env var takes precedence over workspace/buffer_auth.json."""
    env_key = os.environ.get(ENV_API_KEY, "").strip()
    if env_key:
        return env_key
    path = auth_path(workspace)
    if not path.is_file():
        return ""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return str(raw.get("api_key") or "").strip()
    except (OSError, ValueError):
        pass
    return ""


def api_key_source(workspace: Path) -> str:
    """Return where the active Buffer API key is loaded from: 'env', 'file', or 'none'."""
    if os.environ.get(ENV_API_KEY, "").strip():
        return "env"
    path = auth_path(workspace)
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and str(raw.get("api_key") or "").strip():
                return "file"
        except (OSError, ValueError):
            pass
    return "none"


def save_api_key(workspace: Path, api_key: str) -> Path:
    """Persist Buffer API key atomically to root workspace/buffer_auth.json with mode 0600."""
    clean = str(api_key or "").strip()
    if not clean:
        raise ValueError("[buffer] API key cannot be empty")
    path = auth_path(workspace)
    payload = {
        "api_key": clean,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _write_private_json(path, payload)
    return path


def clear_api_key(workspace: Path) -> None:
    """Remove stored Buffer API key from workspace/buffer_auth.json."""
    path = auth_path(workspace)
    if path.exists():
        path.unlink(missing_ok=True)
        print(f"[buffer] Removed {path.name}")


def mask_api_key(api_key: str) -> str:
    """Return a safe masked hint that never exposes the full API key."""
    clean = str(api_key or "").strip()
    if not clean:
        return ""
    if len(clean) <= 8:
        return "••••"
    return f"••••{clean[-4:]}"


def get_status(workspace: Path, cfg: dict[str, Any] | None) -> dict[str, Any]:
    """Return UI/CLI-safe Buffer status snapshot (never exposes the raw API key)."""
    key = load_api_key(workspace)
    bcfg = buffer_cfg(cfg)
    org_id = str(bcfg.get("organization_id") or "").strip()
    chan_id = str(bcfg.get("channel_id") or "").strip()
    post_mode = str(bcfg.get("post_mode") or "shareNow").strip()
    if post_mode not in POST_MODES:
        post_mode = "shareNow"
    return {
        "has_api_key": bool(key),
        "api_key_hint": mask_api_key(key),
        "key_source": api_key_source(workspace),
        "enabled": bool(bcfg.get("enabled", False)),
        "organization_id": org_id,
        "channel_id": chan_id,
        "post_mode": post_mode,
        "scheduling_type": str(bcfg.get("scheduling_type") or "automatic").strip() or "automatic",
        "include_hashtags": bool(bcfg.get("include_hashtags", True)),
        "thumbnail_offset_ms": max(0, int(bcfg.get("thumbnail_offset_ms", 1000))),
        "configured": bool(key and chan_id),
    }


# ----------------------------------------------------------------------------- sanitization & retry helpers
def _sanitize_error(text: str, secrets_to_mask: tuple[str, ...] = ()) -> str:
    """Redact literal keys and common auth headers/tokens from error messages."""
    cleaned = str(text or "").strip()
    for sec in secrets_to_mask:
        if sec:
            cleaned = cleaned.replace(sec, "[REDACTED]")
    cleaned = re.sub(
        r'(?i)"(api_key|access_token|refresh_token|authorization|token)"\s*:\s*"[^"]*"',
        r'"\1":"[REDACTED]"',
        cleaned,
    )
    cleaned = re.sub(
        r"(?i)(authorization|bearer|api_key|access_token)\s*[:=]\s*[^\s&\"',}]+",
        r"\1=[REDACTED]",
        cleaned,
    )
    cleaned = re.sub(r"(?i)bearer\s+\S+", "Bearer [REDACTED]", cleaned)
    return cleaned[:400]


def _parse_retry_after(header_val: str | None, default_delay: float) -> float:
    """Parse HTTP Retry-After header (seconds or HTTP-date), bounded to [0.5, 60.0]s."""
    raw = str(header_val or "").strip()
    if not raw:
        return default_delay
    try:
        return min(60.0, max(0.5, float(raw)))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return min(60.0, max(0.5, delta))
    except (TypeError, ValueError, OverflowError):
        return default_delay


# ----------------------------------------------------------------------------- Buffer GraphQL client
def _graphql(
    api_key: str,
    query: str,
    variables: dict[str, Any] | None = None,
    *,
    api_url: str = DEFAULT_API_URL,
    timeout: float = 30.0,
    max_retries: int = DEFAULT_GRAPHQL_RETRIES,
) -> dict[str, Any]:
    """Execute a Buffer GraphQL query or mutation with retries, sanitized errors, and MutationError checks."""
    key = str(api_key or "").strip()
    if not key:
        raise RuntimeError(
            "[buffer] Buffer API key is missing. Set BUFFER_API_KEY or save it in workspace/buffer_auth.json."
        )

    url = str(api_url or DEFAULT_API_URL).strip()
    body: dict[str, Any] = {"query": query}
    if variables is not None:
        body["variables"] = variables

    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    last_exc: Exception | None = None
    attempts = max(1, int(max_retries))

    for attempt in range(1, attempts + 1):
        try:
            resp = requests.post(url, headers=headers, json=body, timeout=float(timeout))
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < attempts:
                delay = min(30.0, 1.5 * (2 ** (attempt - 1)))
                time.sleep(delay)
                continue
            raise RuntimeError(
                f"[buffer] Network error calling Buffer API: {_sanitize_error(str(exc), (key,))}"
            ) from None

        if resp.status_code == 429 or 500 <= resp.status_code < 600:
            if attempt < attempts:
                default_delay = min(30.0, 1.5 * (2 ** (attempt - 1)))
                delay = _parse_retry_after(resp.headers.get("Retry-After"), default_delay)
                time.sleep(delay)
                continue
            raise RuntimeError(
                f"[buffer] Buffer API temporary error (HTTP {resp.status_code}): "
                f"{_sanitize_error(resp.text, (key,))}"
            )

        if resp.status_code == 401:
            raise RuntimeError("[buffer] Unauthorized (HTTP 401): invalid or revoked Buffer API key.")
        if resp.status_code == 403:
            raise RuntimeError(
                "[buffer] Forbidden (HTTP 403): Buffer API key lacks required permissions for this operation."
            )
        if resp.status_code < 200 or resp.status_code >= 300:
            detail = _extract_graphql_http_error(resp, key)
            raise RuntimeError(f"[buffer] Buffer API request failed (HTTP {resp.status_code}): {detail}")

        try:
            payload = resp.json()
        except ValueError:
            raise RuntimeError(
                f"[buffer] Invalid JSON response from Buffer API: {_sanitize_error(resp.text, (key,))}"
            ) from None

        if not isinstance(payload, dict):
            raise RuntimeError("[buffer] Unexpected non-object JSON response from Buffer API.")

        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            msgs = [
                str(e.get("message") if isinstance(e, dict) else e).strip()
                for e in errors
                if e
            ]
            joined = "; ".join(m for m in msgs if m) or "Unknown GraphQL error"
            raise RuntimeError(f"[buffer] GraphQL error: {_sanitize_error(joined, (key,))}")

        data = payload.get("data")
        if not isinstance(data, dict):
            raise RuntimeError("[buffer] Buffer API response contained no data object.")

        # Surface union MutationError branches (e.g. createPost -> { "message": "..." })
        for field_name, val in data.items():
            if isinstance(val, dict) and "message" in val and "post" not in val and "id" not in val:
                mut_msg = _sanitize_error(str(val.get("message") or "Unknown mutation error"), (key,))
                raise RuntimeError(f"[buffer] {field_name} failed: {mut_msg}")

        return data

    raise RuntimeError(
        f"[buffer] Request failed after {attempts} attempts: {_sanitize_error(str(last_exc or ''), (key,))}"
    )


def _extract_graphql_http_error(resp: requests.Response, api_key: str) -> str:
    try:
        payload = resp.json()
        if isinstance(payload, dict):
            errors = payload.get("errors")
            if isinstance(errors, list) and errors:
                msgs = [
                    str(e.get("message") if isinstance(e, dict) else e).strip()
                    for e in errors
                    if e
                ]
                if msgs:
                    return _sanitize_error("; ".join(msgs), (api_key,))
            if payload.get("message"):
                return _sanitize_error(str(payload["message"]), (api_key,))
    except ValueError:
        pass
    return _sanitize_error(resp.text, (api_key,))


def test_connection(
    cfg: dict[str, Any],
    workspace: Path,
    *,
    api_key_override: str | None = None,
) -> dict[str, Any]:
    """Verify Buffer API key, fetch all organizations and channels, and mark TikTok channels."""
    key = str(api_key_override or "").strip() or load_api_key(workspace)
    if not key:
        return {
            "ok": False,
            "organizations": [],
            "channels": [],
            "error": "Buffer API key is not configured. Save a key in workspace/buffer_auth.json or set BUFFER_API_KEY.",
        }

    bcfg = buffer_cfg(cfg)
    api_url = str(bcfg.get("api_url") or DEFAULT_API_URL).strip()
    timeout = min(60.0, float(bcfg.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS))

    try:
        org_data = _graphql(key, QUERY_ORGANIZATIONS, None, api_url=api_url, timeout=timeout)
        account = org_data.get("account") if isinstance(org_data.get("account"), dict) else {}
        raw_orgs = account.get("organizations") if isinstance(account.get("organizations"), list) else []

        organizations: list[dict[str, str]] = []
        channels: list[dict[str, Any]] = []

        for org in raw_orgs:
            if not isinstance(org, dict):
                continue
            org_id = str(org.get("id") or "").strip()
            org_name = str(org.get("name") or "").strip()
            if not org_id:
                continue
            organizations.append({"id": org_id, "name": org_name})

            ch_data = _graphql(
                key,
                QUERY_CHANNELS,
                {"orgId": org_id},
                api_url=api_url,
                timeout=timeout,
            )
            raw_channels = ch_data.get("channels") if isinstance(ch_data.get("channels"), list) else []
            for ch in raw_channels:
                if not isinstance(ch, dict):
                    continue
                ch_id = str(ch.get("id") or "").strip()
                if not ch_id:
                    continue
                service = str(ch.get("service") or "").strip().lower()
                display_name = str(ch.get("displayName") or ch.get("name") or ch_id).strip()
                channels.append(
                    {
                        "id": ch_id,
                        "organization_id": org_id,
                        "organization_name": org_name,
                        "name": str(ch.get("name") or "").strip(),
                        "display_name": display_name,
                        "displayName": display_name,
                        "service": service,
                        "is_tiktok": service == "tiktok",
                        "is_locked": bool(ch.get("isLocked", False)),
                        "is_disconnected": bool(ch.get("isDisconnected", False)),
                        "is_queue_paused": bool(ch.get("isQueuePaused", False)),
                    }
                )

        # Put connected TikTok channels first for easy selection
        channels.sort(
            key=lambda c: (
                0 if c["is_tiktok"] else 1,
                1 if c["is_disconnected"] else 0,
                c["service"],
                c["display_name"].lower(),
            )
        )
        return {
            "ok": True,
            "organizations": organizations,
            "channels": channels,
            "error": "",
        }
    except Exception as exc:
        return {
            "ok": False,
            "organizations": [],
            "channels": [],
            "error": _sanitize_error(str(exc), (key,)),
        }


# ----------------------------------------------------------------------------- tus 1.0.0 direct video upload
def build_tus_upload_metadata(filename: str, organization_id: str) -> str:
    """Build tus 1.0.0 Upload-Metadata header: filename <b64>,organizationId <b64>."""
    b64_name = base64.b64encode(str(filename).encode("utf-8")).decode("ascii")
    b64_org = base64.b64encode(str(organization_id).encode("utf-8")).decode("ascii")
    return f"filename {b64_name},organizationId {b64_org}"


def _extract_asset_payload(resp: requests.Response, api_key: str) -> dict[str, Any]:
    try:
        payload = resp.json()
    except ValueError:
        raise RuntimeError(
            f"[buffer] Video upload returned non-JSON response: {_sanitize_error(resp.text, (api_key,))}"
        ) from None
    if not isinstance(payload, dict):
        raise RuntimeError("[buffer] Video upload returned unexpected response format.")
    asset_id = str(payload.get("id") or "").strip()
    if not asset_id and isinstance(payload.get("asset"), dict):
        asset_id = str(payload["asset"].get("id") or "").strip()
        if asset_id:
            payload = dict(payload["asset"])
    if not asset_id:
        raise RuntimeError(
            f"[buffer] Video upload response missing asset 'id': {_sanitize_error(json.dumps(payload), (api_key,))}"
        )
    return payload


def _raise_if_upload_error(resp: requests.Response, expected: tuple[int, ...], stage: str, api_key: str) -> None:
    if resp.status_code in expected:
        return
    if resp.status_code == 403:
        raise RuntimeError(
            "[buffer] Video upload forbidden (HTTP 403): your Buffer API key needs the 'assets:write' scope."
        )
    if resp.status_code == 401:
        raise RuntimeError("[buffer] Video upload unauthorized (HTTP 401): invalid or revoked Buffer API key.")
    raise RuntimeError(
        f"[buffer] {stage} failed (HTTP {resp.status_code}): {_sanitize_error(resp.text, (api_key,))}"
    )


def upload_video_asset(
    mp4_path: Path,
    organization_id: str,
    api_key: str,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """Upload a local MP4 directly to Buffer's tus 1.0.0 upload endpoint and return the asset JSON dict."""
    path = Path(mp4_path)
    if not path.is_file():
        raise FileNotFoundError(f"[buffer] Video file not found: {path}")

    file_size = path.stat().st_size
    if file_size <= 0:
        raise ValueError(f"[buffer] Video file is empty: {path}")

    org_id = str(organization_id or "").strip()
    key = str(api_key or "").strip()
    if not org_id:
        raise ValueError("[buffer] organization_id is required to upload video assets.")
    if not key:
        raise ValueError("[buffer] Buffer API key is required to upload video assets.")

    bcfg = buffer_cfg(cfg)
    upload_url = str(bcfg.get("upload_url") or DEFAULT_UPLOAD_URL).strip()
    timeout = float(bcfg.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)
    metadata = build_tus_upload_metadata(path.name, org_id)

    size_mb = file_size / (1024 * 1024)
    print(f"[buffer] Uploading {path.name} ({size_mb:.1f} MB) to Buffer...")

    # Fast single-request tus upload for clips <= 100 MB
    if file_size <= SINGLE_UPLOAD_MAX_BYTES:
        headers = {
            "Authorization": f"Bearer {key}",
            "Tus-Resumable": "1.0.0",
            "Upload-Length": str(file_size),
            "Upload-Metadata": metadata,
            "Content-Type": "application/offset+octet-stream",
            "Content-Length": str(file_size),
        }
        try:
            with path.open("rb") as fh:
                resp = requests.post(upload_url, headers=headers, data=fh, timeout=timeout)
        except requests.RequestException as exc:
            raise RuntimeError(
                f"[buffer] Network error during video upload: {_sanitize_error(str(exc), (key,))}"
            ) from None
        _raise_if_upload_error(resp, (200, 201), "Video upload", key)
        asset = _extract_asset_payload(resp, key)
        print(f"[buffer] Uploaded {path.name} (asset_id={asset['id']})")
        return asset

    # Standard tus 1.0.0 creation + chunked PATCH for files > 100 MB
    create_headers = {
        "Authorization": f"Bearer {key}",
        "Tus-Resumable": "1.0.0",
        "Upload-Length": str(file_size),
        "Upload-Metadata": metadata,
    }
    try:
        create_resp = requests.post(upload_url, headers=create_headers, data=b"", timeout=timeout)
    except requests.RequestException as exc:
        raise RuntimeError(
            f"[buffer] Network error creating tus upload: {_sanitize_error(str(exc), (key,))}"
        ) from None
    _raise_if_upload_error(create_resp, (200, 201), "tus upload creation", key)

    location = str(create_resp.headers.get("Location") or "").strip()
    if not location:
        raise RuntimeError("[buffer] tus upload creation returned no Location header.")
    patch_url = urllib.parse.urljoin(upload_url.rstrip("/") + "/", location)

    offset = 0
    final_resp: requests.Response | None = None
    with path.open("rb") as fh:
        while offset < file_size:
            fh.seek(offset)
            chunk = fh.read(TUS_CHUNK_BYTES)
            if not chunk:
                break
            patch_headers = {
                "Authorization": f"Bearer {key}",
                "Tus-Resumable": "1.0.0",
                "Upload-Offset": str(offset),
                "Content-Type": "application/offset+octet-stream",
                "Content-Length": str(len(chunk)),
            }

            resp: requests.Response | None = None
            for attempt in range(1, DEFAULT_GRAPHQL_RETRIES + 1):
                try:
                    resp = requests.patch(patch_url, headers=patch_headers, data=chunk, timeout=timeout)
                except requests.RequestException as exc:
                    if attempt < DEFAULT_GRAPHQL_RETRIES:
                        time.sleep(min(20.0, 2.0 * attempt))
                        continue
                    raise RuntimeError(
                        f"[buffer] Network error during tus PATCH at offset {offset}: "
                        f"{_sanitize_error(str(exc), (key,))}"
                    ) from None
                if resp.status_code == 429 or 500 <= resp.status_code < 600:
                    if attempt < DEFAULT_GRAPHQL_RETRIES:
                        delay = _parse_retry_after(resp.headers.get("Retry-After"), 2.0 * attempt)
                        time.sleep(delay)
                        continue
                break

            assert resp is not None
            _raise_if_upload_error(resp, (200, 201, 204), f"tus PATCH (offset {offset})", key)
            final_resp = resp
            next_off_hdr = str(resp.headers.get("Upload-Offset") or "").strip()
            if next_off_hdr.isdigit():
                offset = int(next_off_hdr)
            else:
                offset += len(chunk)

    if final_resp is None:
        raise RuntimeError("[buffer] Chunked upload completed without server response.")
    asset = _extract_asset_payload(final_resp, key)
    print(f"[buffer] Uploaded {path.name} in chunks (asset_id={asset['id']})")
    return asset


# ----------------------------------------------------------------------------- caption & publishing
def _item_attr(item: Any, name: str, default: Any = "") -> Any:
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def format_buffer_caption(item: Any, cfg: dict[str, Any] | None = None) -> str:
    """Build caption from title + description + optional hashtags within TikTok's 2,200-char limit."""
    bcfg = buffer_cfg(cfg)
    include_tags = bool(bcfg.get("include_hashtags", True))

    title = " ".join(str(_item_attr(item, "post_title", "") or "").split()).strip()
    desc = " ".join(str(_item_attr(item, "description", "") or "").split()).strip()
    raw_tags = _item_attr(item, "hashtags", []) or []
    tags: list[str] = []
    if include_tags:
        if isinstance(raw_tags, str):
            raw_tags = re.split(r"[\s,;]+", raw_tags)
        seen: set[str] = set()
        for t in raw_tags:
            clean = str(t or "").strip().lstrip("#")
            if clean and clean.lower() not in seen:
                seen.add(clean.lower())
                tags.append(f"#{clean}")

    parts: list[str] = []
    if title:
        parts.append(title)
    if desc and desc.lower() != title.lower():
        parts.append(desc)
    if tags:
        parts.append(" ".join(tags))

    if parts:
        caption = "\n\n".join(parts)
    else:
        fallback = str(_item_attr(item, "caption", "") or "").strip()
        if not include_tags and fallback:
            fallback = " ".join(tok for tok in fallback.split() if not tok.startswith("#")).strip()
        caption = fallback or str(_item_attr(item, "stem", "") or "").strip()

    if len(caption) > MAX_CAPTION_CHARS:
        caption = caption[: MAX_CAPTION_CHARS - 1].rstrip() + "…"
    return caption


def _normalize_due_at(scheduled_at: str | float | int | None) -> str:
    if scheduled_at is None:
        return ""
    if isinstance(scheduled_at, (int, float)):
        return datetime.fromtimestamp(float(scheduled_at), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    clean = str(scheduled_at).strip()
    if not clean:
        return ""
    # Validate ISO-8601 format
    try:
        parsed = datetime.fromisoformat(clean.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise ValueError(
            f"[buffer] Invalid ISO-8601 scheduled_at timestamp: {clean!r} (expected e.g. '2026-01-01T15:00:00Z')"
        ) from None


def _resolve_organization_id(api_key: str, cfg: dict[str, Any], configured_org_id: str) -> str:
    if configured_org_id:
        return configured_org_id
    bcfg = buffer_cfg(cfg)
    api_url = str(bcfg.get("api_url") or DEFAULT_API_URL).strip()
    timeout = min(60.0, float(bcfg.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS))
    data = _graphql(api_key, QUERY_ORGANIZATIONS, None, api_url=api_url, timeout=timeout)
    account = data.get("account") if isinstance(data.get("account"), dict) else {}
    orgs = [o for o in (account.get("organizations") or []) if isinstance(o, dict) and o.get("id")]
    if len(orgs) == 1:
        return str(orgs[0]["id"]).strip()
    if not orgs:
        raise RuntimeError("[buffer] No Buffer organizations found for this account.")
    raise RuntimeError(
        f"[buffer] Account has {len(orgs)} organizations — set buffer.organization_id in config.json "
        "(run --buffer-test to list IDs)."
    )


def publish_item(
    item: Any,
    cfg: dict[str, Any],
    workspace: Path,
    *,
    mode: str | None = None,
    scheduled_at: str | None = None,
    dry_run: bool = False,
) -> BufferPublishResult:
    """Publish or schedule a single rendered 9:16 clip via Buffer API."""
    bcfg = buffer_cfg(cfg)
    raw_mp4 = _item_attr(item, "mp4_path", "")
    mp4_path = Path(raw_mp4) if raw_mp4 else Path()
    if not raw_mp4 or not mp4_path.is_file():
        raise FileNotFoundError(f"[buffer] Clip MP4 file not found: {raw_mp4 or '(empty)'}")

    api_key = load_api_key(workspace)
    if not api_key:
        raise RuntimeError(
            "[buffer] Buffer API key is not configured. Save it in workspace/buffer_auth.json "
            "(via Publish -> Buffer) or set the BUFFER_API_KEY environment variable."
        )

    channel_id = str(bcfg.get("channel_id") or "").strip()
    if not channel_id:
        raise RuntimeError(
            "[buffer] buffer.channel_id is not configured. Run --buffer-test or load channels in the UI to pick one."
        )

    organization_id = str(bcfg.get("organization_id") or "").strip()
    due_at = _normalize_due_at(scheduled_at)

    if mode is not None and str(mode).strip():
        eff_mode = str(mode).strip()
    elif due_at:
        eff_mode = "customScheduled"
    else:
        eff_mode = str(bcfg.get("post_mode") or "shareNow").strip()

    if eff_mode not in POST_MODES:
        raise ValueError(f"[buffer] Invalid post_mode {eff_mode!r} (expected one of {', '.join(POST_MODES)})")

    if eff_mode == "customScheduled" and not due_at:
        raise ValueError("[buffer] post_mode='customScheduled' requires a scheduled_at (ISO-8601 dueAt) timestamp.")

    scheduling_type = str(bcfg.get("scheduling_type") or "automatic").strip() or "automatic"
    thumbnail_offset_ms = max(0, int(bcfg.get("thumbnail_offset_ms", 1000)))
    caption = format_buffer_caption(item, cfg)

    if dry_run:
        if not organization_id:
            raise RuntimeError(
                "[buffer] buffer.organization_id is not configured. Run --buffer-test or select a channel in the UI."
            )
        first_line = caption.splitlines()[0] if caption else ""
        due_note = f" | dueAt={due_at}" if due_at else ""
        print(
            f"[buffer] [DRY-RUN] {mp4_path.name} | org={organization_id} | channel={channel_id} | "
            f"mode={eff_mode} | schedulingType={scheduling_type}{due_note} | "
            f"thumbOffset={thumbnail_offset_ms}ms"
        )
        print(f"[buffer] [DRY-RUN] Caption ({len(caption)} chars): {first_line[:100]}")
        return BufferPublishResult(
            ok=True,
            post_id="dry_run_buffer_post",
            asset_id="dry_run_buffer_asset",
            status="DRY_RUN",
            channel_id=channel_id,
            organization_id=organization_id,
            mode=eff_mode,
            due_at=due_at,
            caption=caption,
            file=mp4_path.name,
            dry_run=True,
        )

    resolved_org = _resolve_organization_id(api_key, cfg, organization_id)
    asset = upload_video_asset(mp4_path, resolved_org, api_key, cfg)
    asset_id = str(asset["id"]).strip()

    create_input: dict[str, Any] = {
        "text": caption,
        "channelId": channel_id,
        "schedulingType": scheduling_type,
        "mode": eff_mode,
        "assets": [
            {
                "video": {
                    "id": asset_id,
                    "metadata": {
                        "thumbnailOffset": thumbnail_offset_ms,
                    },
                }
            }
        ],
    }
    if due_at and eff_mode == "customScheduled":
        create_input["dueAt"] = due_at

    api_url = str(bcfg.get("api_url") or DEFAULT_API_URL).strip()
    timeout = float(bcfg.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)

    data = _graphql(
        api_key,
        MUTATION_CREATE_POST,
        {"input": create_input},
        api_url=api_url,
        timeout=timeout,
    )
    created = data.get("createPost") if isinstance(data.get("createPost"), dict) else {}
    post = created.get("post") if isinstance(created.get("post"), dict) else {}
    post_id = str(post.get("id") or "").strip()
    if not post_id:
        raise RuntimeError("[buffer] createPost succeeded without returning a post ID.")

    post_due_at = str(post.get("dueAt") or due_at or "").strip()
    final_status = "SCHEDULED_BUFFER" if eff_mode in ("addToQueue", "customScheduled") else "PUBLISHED_BUFFER"
    due_suffix = f", dueAt={post_due_at}" if post_due_at else ""
    print(f"[buffer] Published {mp4_path.name} via Buffer (post_id={post_id}, mode={eff_mode}{due_suffix})")

    return BufferPublishResult(
        ok=True,
        post_id=post_id,
        asset_id=asset_id,
        status=final_status,
        channel_id=channel_id,
        organization_id=resolved_org,
        mode=eff_mode,
        due_at=post_due_at,
        caption=caption,
        file=mp4_path.name,
        dry_run=False,
    )


def publish_single_video(
    workspace: Path,
    cfg: dict[str, Any],
    item: Any,
    *,
    mode: str | None = None,
    scheduled_at: str | None = None,
    dry_run: bool = False,
) -> tuple[str, str]:
    """Queue-worker wrapper matching youtube_pub / instagram_pub return signature: (post_id, status)."""
    res = publish_item(item, cfg, workspace, mode=mode, scheduled_at=scheduled_at, dry_run=dry_run)
    return res.post_id, res.status


def publish_batch(
    items: Iterable[Any],
    cfg: dict[str, Any],
    workspace: Path,
    *,
    mode: str | None = None,
    scheduled_times: Iterable[str | None] | None = None,
    dry_run: bool = False,
) -> list[BufferPublishResult]:
    """Publish a sequence of clips via Buffer, catching per-clip errors without aborting remaining items."""
    item_list = list(items)
    sched_list = list(scheduled_times) if scheduled_times is not None else [None] * len(item_list)
    if len(sched_list) < len(item_list):
        sched_list.extend([None] * (len(item_list) - len(sched_list)))

    api_key = load_api_key(workspace)
    results: list[BufferPublishResult] = []
    for item, sched_at in zip(item_list, sched_list):
        raw_mp4 = _item_attr(item, "mp4_path", "")
        fname = Path(raw_mp4).name if raw_mp4 else str(_item_attr(item, "stem", "clip"))
        try:
            res = publish_item(
                item,
                cfg,
                workspace,
                mode=mode,
                scheduled_at=sched_at,
                dry_run=dry_run,
            )
            results.append(res)
        except Exception as exc:
            err_msg = _sanitize_error(str(exc) or exc.__class__.__name__, (api_key,))
            print(f"[buffer] FAILED {fname}: {err_msg}")
            results.append(
                BufferPublishResult(
                    ok=False,
                    status="FAILED",
                    file=fname,
                    dry_run=dry_run,
                    error=err_msg,
                )
            )
    return results
