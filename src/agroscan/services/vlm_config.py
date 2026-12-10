"""Shared VLM runtime configuration and LM Studio model discovery.

Allows developers with heterogeneous GPU hardware (e.g., 4 GB VRAM laptops running
``qwen2.5-vl-3b-instruct`` alongside 8–16 GB workstations running 7B/8B models) to
share one codebase without Git merge conflicts or hardcoded model-ID mismatches.

Resolution precedence (highest to lowest):
  1. Process environment variables (``AGROSCAN_VLM_*``)
  2. Local ``.env`` file at the repository root (git-ignored)
  3. Workstation ``AppSettings`` / ``AgroScan.ini`` (outside the repo)
  4. Safe cross-hardware defaults (``model="auto"``, 512px JPEG, 450 max tokens, 120s timeout)
"""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Optional, Sequence
import urllib.error
import urllib.parse
import urllib.request


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect blocked ({msg})", headers, fp)

from agroscan.services.app_settings import AppSettings, ConnectionSettings
from agroscan.services.database import parse_env_file

AUTO_MODEL_VALUE = "auto"
DEFAULT_VLM_MODEL = AUTO_MODEL_VALUE
DEFAULT_MAX_IMAGE_DIM = 512
DEFAULT_JPEG_QUALITY = 82
DEFAULT_MAX_TOKENS = 450
DEFAULT_UPSTREAM_TIMEOUT_S = 120.0

_DISCOVERY_CACHE_LOCK = threading.Lock()
# maps models_url -> (timestamp_monotonic, list_of_model_ids)
_DISCOVERY_CACHE: dict[str, tuple[float, list[str]]] = {}


@dataclass(frozen=True)
class VlmRuntimeConfig:
    """Resolved local VLM inference configuration for the current workstation."""

    model: str = DEFAULT_VLM_MODEL
    max_image_dim: int = DEFAULT_MAX_IMAGE_DIM
    jpeg_quality: int = DEFAULT_JPEG_QUALITY
    max_tokens: int = DEFAULT_MAX_TOKENS
    upstream_timeout_s: float = DEFAULT_UPSTREAM_TIMEOUT_S


def is_auto_model(model_name: Optional[str]) -> bool:
    """Return True when ``model_name`` requests automatic LM Studio model discovery."""
    cleaned = (model_name or "").strip().lower()
    return cleaned in ("", "auto", "default")


def _parse_int(raw: str, default: int, *, min_val: int, max_val: int) -> int:
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    if val == 0 and min_val == 0:
        return 0
    return max(min_val, min(max_val, val))


def _parse_float(raw: str, default: float, *, min_val: float, max_val: float) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return max(min_val, min(max_val, val))


def resolve_vlm_config(
    settings: Optional[AppSettings | ConnectionSettings] = None,
    env_path: Optional[Path] = None,
) -> VlmRuntimeConfig:
    """Resolve VLM settings from ``os.environ`` > ``.env`` > ``ConnectionSettings`` > defaults."""
    if isinstance(settings, ConnectionSettings):
        conn_settings: Optional[ConnectionSettings] = settings
    elif isinstance(settings, AppSettings):
        conn_settings = settings.load()
    else:
        conn_settings = None

    file_env = parse_env_file(env_path)

    def _get(env_key: str, fallback: str) -> str:
        if env_key in os.environ and os.environ[env_key].strip():
            return os.environ[env_key].strip()
        if env_key in file_env and file_env[env_key].strip():
            return file_env[env_key].strip()
        return fallback

    settings_model = (
        conn_settings.ai_model.strip()
        if conn_settings is not None and getattr(conn_settings, "ai_model", "").strip()
        else DEFAULT_VLM_MODEL
    )
    model = _get("AGROSCAN_VLM_MODEL", settings_model) or DEFAULT_VLM_MODEL

    max_image_dim = _parse_int(
        _get("AGROSCAN_VLM_MAX_IMAGE_DIM", str(DEFAULT_MAX_IMAGE_DIM)),
        DEFAULT_MAX_IMAGE_DIM,
        min_val=0,
        max_val=2048,
    )
    if 0 < max_image_dim < 256:
        max_image_dim = 256

    jpeg_quality = _parse_int(
        _get("AGROSCAN_VLM_JPEG_QUALITY", str(DEFAULT_JPEG_QUALITY)),
        DEFAULT_JPEG_QUALITY,
        min_val=50,
        max_val=95,
    )
    max_tokens = _parse_int(
        _get("AGROSCAN_VLM_MAX_TOKENS", str(DEFAULT_MAX_TOKENS)),
        DEFAULT_MAX_TOKENS,
        min_val=128,
        max_val=2048,
    )
    upstream_timeout_s = _parse_float(
        _get("AGROSCAN_VLM_UPSTREAM_TIMEOUT_S", str(DEFAULT_UPSTREAM_TIMEOUT_S)),
        DEFAULT_UPSTREAM_TIMEOUT_S,
        min_val=5.0,
        max_val=300.0,
    )
    return VlmRuntimeConfig(
        model=model,
        max_image_dim=max_image_dim,
        jpeg_quality=jpeg_quality,
        max_tokens=max_tokens,
        upstream_timeout_s=upstream_timeout_s,
    )


def models_url_from_chat_url(chat_url: str) -> str:
    """Derive ``.../v1/models`` from an LM Studio / OpenAI chat completions URL."""
    cleaned = chat_url.strip().rstrip("/")
    if cleaned.endswith("/v1/chat/completions"):
        return cleaned[: -len("/chat/completions")] + "/models"
    if cleaned.endswith("/v1"):
        return cleaned + "/models"
    return cleaned + "/v1/models"


def pick_lm_studio_vision_model(
    model_ids: Sequence[str],
    preferred: str = AUTO_MODEL_VALUE,
) -> Optional[str]:
    """Select the best loaded vision/chat model from LM Studio ``/v1/models``.

    Embedding and reranking models (e.g. ``text-embedding-nomic-embed-text-v1.5``)
    are always excluded so Deep Analysis never routes to a non-vision model.
    """
    cleaned = [str(m).strip() for m in model_ids if str(m).strip()]
    if not cleaned:
        return None
    if not is_auto_model(preferred) and preferred.strip() in cleaned:
        return preferred.strip()

    skip_tokens = ("embed", "rerank", "bge-")
    candidates = [m for m in cleaned if not any(tok in m.casefold() for tok in skip_tokens)]
    if not candidates:
        return None

    vision_tokens = ("-vl", "_vl", "vl-", "vision", "llava", "minicpm", "pixtral", "internvl")
    for m in candidates:
        low = m.casefold()
        if any(tok in low for tok in vision_tokens):
            return m
    for m in candidates:
        if "qwen" in m.casefold():
            return m
    return candidates[0]


def clear_model_cache() -> None:
    """Clear cached ``/v1/models`` discovery responses (useful in tests)."""
    with _DISCOVERY_CACHE_LOCK:
        _DISCOVERY_CACHE.clear()


def _default_open_for_url(url: str) -> Callable[..., Any]:
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"Unsupported VLM URL scheme: {url!r}")
    if parts.username or parts.password:
        raise ValueError("Embedded credentials are not permitted in VLM URL.")
    host = (parts.hostname or "").strip().lower()
    is_loopback = host == "localhost"
    if not is_loopback and host:
        try:
            ip_obj = ipaddress.ip_address(host)
        except ValueError:
            ip_obj = None
        if ip_obj is not None:
            is_loopback = ip_obj.is_loopback
            if not is_loopback:
                allow_lan = os.environ.get("AGROSCAN_ALLOW_LAN_VLM", "").strip() == "1"
                if allow_lan and ip_obj.is_private and not ip_obj.is_unspecified and not ip_obj.is_multicast:
                    return urllib.request.build_opener(_NoRedirectHandler()).open
    if is_loopback:
        if getattr(urllib.request.urlopen, "__module__", "") != "urllib.request":
            return urllib.request.urlopen
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler()).open
    raise ValueError(f"Refusing non-loopback VLM host {host!r} for model discovery.")


def discover_lm_studio_model(
    chat_url: str,
    preferred: str = AUTO_MODEL_VALUE,
    *,
    open_request: Optional[Callable[..., Any]] = None,
    force_refresh: bool = False,
    cache_ttl_s: float = 30.0,
) -> Optional[str]:
    """Query ``GET /v1/models`` (with a short TTL cache) and select a vision model."""
    models_url = models_url_from_chat_url(chat_url)
    now = time.monotonic()

    if not force_refresh and cache_ttl_s > 0:
        with _DISCOVERY_CACHE_LOCK:
            cached = _DISCOVERY_CACHE.get(models_url)
            if cached is not None and (now - cached[0]) <= cache_ttl_s:
                return pick_lm_studio_vision_model(cached[1], preferred)

    try:
        opener = open_request or _default_open_for_url(models_url)
        req = urllib.request.Request(models_url, method="GET")
        with opener(req, timeout=3.0) as resp:
            body = json.loads(resp.read(200_000).decode("utf-8"))
        ids = [
            str(item.get("id", "")).strip()
            for item in (body.get("data") or [])
            if isinstance(item, dict) and str(item.get("id", "")).strip()
        ]
        if ids:
            with _DISCOVERY_CACHE_LOCK:
                _DISCOVERY_CACHE[models_url] = (time.monotonic(), ids)
        return pick_lm_studio_vision_model(ids, preferred)
    except Exception:
        return None


def resolve_effective_lm_studio_model(
    chat_url: str,
    configured_model: str,
    *,
    open_request: Optional[Callable[..., Any]] = None,
) -> str:
    """Resolve an explicit or ``auto`` model setting into a concrete LM Studio model ID."""
    if not is_auto_model(configured_model):
        return configured_model.strip()
    discovered = discover_lm_studio_model(
        chat_url,
        AUTO_MODEL_VALUE,
        open_request=open_request,
    )
    return discovered or "local-model"
