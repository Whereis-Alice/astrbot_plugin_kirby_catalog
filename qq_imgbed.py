"""Send Kirby image bytes through ImgBed Ferry's asset integration."""

from __future__ import annotations

import hashlib
import ipaddress
import re
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

FERRY_PLUGIN = "astrbot_plugin_imgbed_ferry"
ASSET_SOURCE = "astrbot_plugin_kirby_catalog"
FERRY_CODES = frozenset(
    {
        "integration_disabled",
        "not_configured",
        "forbidden",
        "quota_exceeded",
        "invalid_asset",
        "asset_expired",
        "file_missing",
        "hash_mismatch",
        "invalid_signature",
        "too_large",
        "upload_failed",
    }
)


class ImgbedError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _public_https_url(url: Any) -> str:
    if not isinstance(url, str) or re.search(r"[\s\x00-\x1f\x7f<>\\]", url):
        raise ImgbedError("invalid_url")
    try:
        parsed = urlsplit(url)
        hostname = (parsed.hostname or "").rstrip(".")
        port = parsed.port
    except ValueError:
        raise ImgbedError("invalid_url") from None
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or port == 0
        or not hostname
    ):
        raise ImgbedError("invalid_url")
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        if "." not in hostname or hostname.endswith(
            (".localhost", ".local", ".internal")
        ):
            raise ImgbedError("invalid_url") from None
    else:
        if not ip.is_global or ip.is_multicast:
            raise ImgbedError("invalid_url")
    return url.replace("(", "%28").replace(")", "%29")


async def upload_image(
    context: Any, event: Any, data: bytes, extension: str, mime: str
) -> str:
    """Upload the image selected by the caller and return a Markdown-safe URL."""
    lookup = getattr(context, "get_registered_star", None)
    metadata = lookup(FERRY_PLUGIN) if callable(lookup) else None
    if metadata is None or getattr(metadata, "activated", True) is False:
        raise ImgbedError("ferry_unavailable")
    ferry = getattr(metadata, "star_cls", None) or getattr(metadata, "star", None)
    upload = getattr(ferry, "upload_asset", None)
    if not callable(upload):
        raise ImgbedError("ferry_unavailable")

    digest = hashlib.sha256(data).hexdigest()
    now = time.time()

    async def read_bytes() -> bytes:
        return data

    asset = {
        "provider": ASSET_SOURCE,
        "api_version": 1,
        "asset_id": digest,
        "filename": f"kirby-image-{digest[:24]}.{extension}",
        "mime_type": mime,
        "size": len(data),
        "sha256": digest,
        "created_at": now,
        "expires_at": now + 60,
        "read_bytes": read_bytes,
    }
    try:
        result = await upload(
            event, asset, folder="kirby_catalog", compress=False, output_format="plain"
        )
    except Exception:  # noqa: BLE001 - keep optional plugin errors out of the reply
        raise ImgbedError("ferry_error") from None
    if not isinstance(result, Mapping):
        raise ImgbedError("invalid_receipt")
    if result.get("success") is not True:
        code = result.get("code")
        raise ImgbedError(
            code if isinstance(code, str) and code in FERRY_CODES else "upload_failed"
        )
    return _public_https_url(result.get("url"))
