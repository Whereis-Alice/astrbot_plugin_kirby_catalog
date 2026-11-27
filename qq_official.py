"""QQ official Markdown, command keyboards and image delivery.

The authenticated client belongs to AstrBot. No application secrets, adapter
patches or button callbacks are required by this plugin.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import re
import secrets
import shutil
import time
from collections import Counter
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from astrbot.api import logger
from astrbot.api import message_components as Comp
from PIL import Image

from .qq_imgbed import ImgbedError
from .qq_imgbed import upload_image as upload_imgbed_image

OFFICIAL_PLATFORMS = frozenset({"qq_official", "qq_official_webhook"})
QQ_IMAGE_STORAGE = "QQ 官方图片存储"
IMGBED_IMAGE_LINK = "自建图床外链"
MEDIA_QUOTA_ERROR = 40035007
MEDIA_CLEANUP_THRESHOLD = 90
MEDIA_QUOTA_CHECK_INTERVAL = 60
KEYBOARD_LIMIT_ERROR = 40034029
IMAGE_REFERENCE_ERRORS = frozenset({40034004, 40035009, 40035010})
TERMINAL_MESSAGE_ERRORS = frozenset(
    {
        40034005,
        40034006,
        40034024,
        40034025,
        40034026,
        40034027,
        40034100,
        40034101,
        40034105,
        40034128,
    }
)
MAX_PAGE_CHARS = 2800
PAGE_TTL = 20 * 60
MAX_PAGE_SESSIONS = 64
MAX_SESSION_CHARS = 400_000


def _route(method: str, path: str, **kwargs: Any) -> Any:
    from botpy.http import Route

    return Route(method, path, **kwargs)


def is_official(event: Any) -> bool:
    getter = getattr(event, "get_platform_name", None)
    try:
        name = getter() if callable(getter) else ""
    except (AttributeError, TypeError, RuntimeError):
        name = ""
    name = name or getattr(getattr(event, "platform_meta", None), "name", "")
    return str(name) in OFFICIAL_PLATFORMS


def platform_key(event: Any) -> str:
    getter = getattr(event, "get_platform_id", None)
    try:
        value = getter() if callable(getter) else ""
    except (AttributeError, TypeError, RuntimeError):
        value = ""
    value = value or getattr(getattr(event, "platform_meta", None), "id", "")
    return str(value or getattr(event, "unified_msg_origin", "")).split(":", 1)[0]


def bot_key(event: Any) -> str:
    # App ID is an identity, never the token or secret. Include the selected
    # adapter so a changed account cannot reuse another app's image registry.
    api = getattr(getattr(event, "bot", None), "api", None)
    token = getattr(getattr(api, "_http", None), "_token", None)
    app_id = str(getattr(token, "app_id", "") or "")
    return hashlib.sha256(f"{platform_key(event)}:{app_id}".encode()).hexdigest()[:24]


def identity_key(event: Any) -> str:
    """Portable collection identity for the same QQ app on another server."""
    api = getattr(getattr(event, "bot", None), "api", None)
    token = getattr(getattr(api, "_http", None), "_token", None)
    app_id = str(getattr(token, "app_id", "") or "")
    return (
        hashlib.sha256(f"qq-app:{app_id}".encode()).hexdigest()[:24]
        if app_id
        else bot_key(event)
    )


def private_scope(event: Any) -> str:
    if not is_official(event):
        return ""
    raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
    author = getattr(raw, "author", None)
    user = str(getattr(author, "user_openid", "") or "")
    if not user or getattr(raw, "group_openid", "") or getattr(raw, "channel_id", ""):
        return ""
    digest = hashlib.sha256(f"{bot_key(event)}:{user}".encode()).hexdigest()[:32]
    return f"qqdm_{digest}"


def escape(value: Any) -> str:
    text = html.escape(str(value or ""), quote=False).replace("\r", "")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    text = re.sub(r"([\\`*_{}\[\]()#!~])", r"\\\1", text)
    return re.sub(r"(?m)^(\s*)([-+]|\d+\.)\s", r"\1\\\2 ", text)


@dataclass(frozen=True)
class Action:
    label: str
    command: str
    primary: bool = False
    owner_only: bool = False
    enter: bool = True
    placeholder: str = ""


@dataclass(frozen=True)
class Presentation:
    heading: str = ""
    intro: str = ""
    summary: str = ""
    actions: tuple[Action, ...] = ()
    replace_caption: bool = False
    paragraphs: bool = False
    card_image: bool = False


def character_actions(
    entry: dict[str, Any], *, wiki: bool = True
) -> tuple[Action, ...]:
    number = int(entry.get("id") or entry.get("catalog_id") or 0)
    actions = [
        Action("角色素材", f"素材 #{number}"),
        Action("查看简介", f"查看简介 #{number}"),
    ]
    # Wiki numbers can be overridden independently of catalogue numbers.
    # Use the actual page title to keep the button bound to this character.
    query = str(
        entry.get("page_title") or entry.get("name_en") or entry.get("name") or ""
    ).strip()
    query = " ".join(query.replace("\x00", "").split())[:250]
    if wiki and query:
        actions.append(Action("卡比百科", f"卡比百科 {query}"))
    return tuple(actions)


def draw_presentation(
    outcome: Any, nickname: str, name: str, *, is_bot: bool, limit: int, wiki: bool
) -> Presentation:
    repeated = outcome.repeated or outcome.existing_today or outcome.all_unlocked
    status = "重复" if repeated else "NEW"
    nickname = " ".join(str(nickname).split())
    name = " ".join(str(name).split())
    subject = "我今天的盟友是" if is_bot else f"{nickname}，你今天的盟友是"
    summary = f"> 今日剩余{outcome.remaining}/{limit} 次"
    actions = []
    if outcome.remaining > 0:
        actions.append(
            Action(
                "Bot再抽一次" if is_bot else "再抽一次",
                "Bot今日盟友" if is_bot else "今日盟友",
                True,
                True,
            )
        )
    actions.append(
        Action(
            "Bot的图鉴" if is_bot else "我的图鉴",
            "Bot盟友图鉴" if is_bot else "我的盟友图鉴",
            owner_only=True,
        )
    )
    actions.extend(character_actions(outcome.entry, wiki=wiki))
    return Presentation(
        heading="",
        intro=f"> {escape(subject)}\n\n> {escape(name)}（{status}）",
        summary=summary,
        actions=tuple(actions),
        replace_caption=True,
        card_image=True,
    )


def description_presentation(
    entry: dict[str, Any], name: str, profile: dict[str, Any]
) -> Presentation:
    """A compact identity block above the original, selectable profile text."""
    name = " ".join(str(name).split())
    english = " ".join(str(profile.get("name_en") or "").split())
    number = int(entry.get("id") or entry.get("catalog_id") or 0)
    identity = f"图鉴 #{number}"
    if english and english.casefold() not in name.casefold():
        identity = f"{english} · {identity}"
    intro = f"**{escape(name)}**\n\n> {escape(identity)}"
    work = " ".join(
        str(
            profile.get("debut_work_zh")
            or profile.get("display_work")
            or entry.get("source")
            or ""
        ).split()
    )
    if work:
        intro += f"\n> 首次登场：{escape(work)}"
    return Presentation(intro=intro, actions=character_actions(entry), paragraphs=True)


def guess_presentation(clue: str, timeout: int, command: str) -> Presentation:
    """Keep the answer private; the button only prepares an editable command."""
    return Presentation(
        intro=f"**认得这位盟友吗？**\n\n> {escape(clue)}",
        summary=(
            f"> 本轮限时 {timeout} 秒\n\n"
            "可点击「开始猜」填写名字并发送，中文名、英文名均可。\n\n"
            "也可引用题目图片直接回复名字；猜错或超时会公布答案。"
        ),
        actions=(
            Action("开始猜", command, primary=True, enter=False, placeholder="<名字>"),
        ),
        replace_caption=True,
    )


def paragraph_markdown(text: str) -> str:
    """Keep source paragraphs; break dense prose only at sentence boundaries."""
    blocks = []
    for paragraph in re.split(r"\n+", str(text).strip()):
        # Existing dialogue is a quote; keep its attribution in the same block.
        if paragraph.startswith(("“", "「", "『", '"')):
            blocks.append("> " + escape(paragraph))
            continue
        if paragraph.startswith("—") and blocks and blocks[-1].startswith("> "):
            blocks[-1] += "\n> " + escape(paragraph)
            continue
        start = 0
        for match in re.finditer(r"[。！？!?][”’」』）)]*|\.(?=\s+[A-Z])", paragraph):
            if match.end() - start >= 180:
                blocks.append(
                    escape(paragraph[start : match.end()].strip()).replace("\n", "  \n")
                )
                start = match.end()
        tail = paragraph[start:].strip()
        if tail:
            blocks.append(escape(tail).replace("\n", "  \n"))
    return "\n\n".join(blocks)


def plain_markdown(text: str) -> str:
    """Undo generated quotes/emphasis and our escaping for plain fallback."""
    text = re.sub(r"(?m)^> ?", "", text)
    text = re.sub(r"(?<!\\)\*\*", "", text)
    text = re.sub(r"\\([\\`*_{}\[\]()#!~+.\-])", r"\1", text)
    return html.unescape(text)


def keyboard(
    actions: tuple[Action, ...], owner: str, template_id: str = ""
) -> dict | None:
    if template_id:
        return {"id": template_id}
    if not actions:
        return None
    # Two main actions, followed by character-specific reading actions.
    groups = [actions[:2], actions[2:5], actions[5:8]]
    rows = []
    for group in groups:
        buttons = []
        for item in group:
            permission = (
                {"type": 0, "specify_user_ids": [owner]}
                if item.owner_only and owner
                else {"type": 2}
            )
            buttons.append(
                {
                    "id": f"kirby_{len(rows)}_{len(buttons)}",
                    "render_data": {
                        "label": item.label[:10],
                        "visited_label": item.label[:10],
                        "style": int(item.primary),
                    },
                    "action": {
                        "type": 2,
                        "permission": permission,
                        "data": item.command,
                        "enter": item.enter,
                        "reply": False,
                        "unsupport_tips": f"请发送：{item.command}{item.placeholder}",
                    },
                }
            )
        if buttons:
            rows.append({"buttons": buttons})
    return {"content": {"rows": rows}}


def fallback_commands(actions: tuple[Action, ...]) -> str:
    return "\n".join(
        f"{item.label}：{item.command}{item.placeholder}" for item in actions
    )


def flatten(components: list[Any], depth: int = 0) -> list[Any] | None:
    if depth > 6:
        return None
    output = []
    for component in components:
        if isinstance(component, (Comp.Plain, Comp.Image)):
            output.append(component)
        elif isinstance(component, Comp.Node):
            nested = flatten(list(component.content), depth + 1)
            if nested is None:
                return None
            output.extend(nested)
        elif isinstance(component, Comp.Nodes):
            nested = flatten(list(component.nodes), depth + 1)
            if nested is None:
                return None
            output.extend(nested)
        elif isinstance(component, (Comp.At, Comp.AtAll, Comp.Reply)):
            continue
        elif isinstance(component, Comp.File):
            output.append(
                Comp.Plain(
                    "QQ 官方 Bot 暂不支持发送本地 HTML 附件。请改用“卡比百科文本”、"
                    "“卡比F文本”或“卡比真格文本”加相应页面名阅读资料。"
                )
            )
        else:
            return None
    return output


def pages_for(components: list[Any]) -> list[list[Any]]:
    """Keep all text and images; QQ receives one readable page per request."""
    pages: list[list[Any]] = [[]]
    chars = 0
    images = 0
    if (
        sum(len(str(item.text)) for item in components if isinstance(item, Comp.Plain))
        > MAX_SESSION_CHARS
    ):
        raise ValueError("QQ reading response exceeds the bounded page cache")
    for component in components:
        if isinstance(component, Comp.Image):
            if images >= 1:
                pages.append([])
                chars = images = 0
            pages[-1].append(component)
            images += 1
            continue
        text = str(component.text)
        if len(text) > MAX_SESSION_CHARS:
            raise ValueError("QQ reading response exceeds the bounded page cache")
        while text:
            available = MAX_PAGE_CHARS - chars
            if available <= 0:
                pages.append([])
                chars = images = 0
                available = MAX_PAGE_CHARS
            cut = min(len(text), available)
            if len(text) > cut:
                boundary = max(text.rfind("\n", 0, cut), text.rfind("。", 0, cut))
                if boundary >= cut // 2:
                    cut = boundary + 1
            pages[-1].append(Comp.Plain(text[:cut]))
            chars += cut
            text = text[cut:]
    return [page for page in pages if page]


@dataclass
class ReadingSession:
    owner: str
    scope: str
    pages: list[list[Any]]
    view: Presentation
    expires: float


def _response_id(response: Any) -> str:
    return (
        str(response.get("id") or "")
        if isinstance(response, dict)
        else str(getattr(response, "id", "") or "")
    )


class APIError(RuntimeError):
    """Keep status/code without logging remote payloads or signed URLs."""

    def __init__(self, status: int, code: int = 0, trace_id: Any = ""):
        self.status, self.code = status, code
        trace = (
            trace_id
            if isinstance(trace_id, str)
            and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", trace_id)
            else ""
        )
        super().__init__(
            f"QQ API status={status} code={code}"
            + (f" trace_id={trace}" if trace else "")
        )


async def _request(api: Any, route: Any, **kwargs: Any) -> Any:
    # Reuse AstrBot's authenticated botpy session. botpy 1.x loses HTTP 400
    # status/code and silently retries some POSTs; neither is safe for fallback.
    http = api._http
    await http.check_session()
    route.is_sandbox = http.is_sandbox
    async with http._session.request(
        route.method,
        route.url,
        headers=dict(http._headers),
        timeout=aiohttp.ClientTimeout(total=30),
        allow_redirects=False,
        **kwargs,
    ) as response:
        try:
            data = (
                await response.json(content_type=None) if response.status != 204 else {}
            )
        except ValueError:
            if 200 <= response.status < 300:
                raise RuntimeError("QQ API returned an invalid receipt") from None
            data = {}
        if not 200 <= response.status < 300:
            error = data if isinstance(data, dict) else {}
            code = str(error.get("code") or error.get("err_code") or "")
            raise APIError(
                response.status,
                int(code) if re.fullmatch(r"[0-9]{1,10}", code) else 0,
                error.get("trace_id") or response.headers.get("X-Tps-trace-ID", ""),
            )
        return data


def _rejected(exc: Exception) -> bool:
    status = getattr(
        exc, "status", getattr(getattr(exc, "response", None), "status", 0)
    )
    if status in {400, 401, 403, 404, 405, 422}:
        return True
    # Some legacy SDK attachment paths still raise these concrete exceptions.
    return type(exc).__module__ == "botpy.errors" and type(exc).__name__ in {
        "AuthenticationFailedError",
        "ForbiddenError",
        "NotFoundError",
        "MethodNotAllowedError",
    }


def _failure_detail(exc: Exception) -> str:
    if isinstance(exc, APIError):
        return str(exc)
    if isinstance(exc, ImgbedError):
        return exc.code
    return type(exc).__name__


class QQOfficialDelivery:
    def __init__(self, root: Path, context: Any = None):
        self.root = Path(root)
        self._context = context
        self.readings: dict[str, ReadingSession] = {}
        self._upload_lock = asyncio.Lock()
        self._slots = asyncio.Semaphore(4)
        self._active_owned: Counter[tuple[str, str]] = Counter()
        self._quota_checked_at: dict[str, float] = {}
        self._owned_path = self.root / "qq_official_media.json"

    @staticmethod
    def _owner(event: Any) -> str:
        return str(event.get_sender_id())

    @staticmethod
    def _scope(event: Any) -> str:
        return f"{platform_key(event)}:{getattr(event, 'unified_msg_origin', '')}"

    def cache_pages(
        self, event: Any, pages: list[list[Any]], view: Presentation
    ) -> str:
        now = time.monotonic()
        self.readings = {
            key: value for key, value in self.readings.items() if value.expires > now
        }
        if len(self.readings) >= MAX_PAGE_SESSIONS:
            oldest = min(self.readings, key=lambda key: self.readings[key].expires)
            del self.readings[oldest]
        token = secrets.token_hex(8)
        self.readings[token] = ReadingSession(
            self._owner(event), self._scope(event), pages, view, now + PAGE_TTL
        )
        return token

    async def _snapshot_pages(self, pages: list[list[Any]]) -> list[list[Any]]:
        # Gallery output names can be reused after a new draw. Preserve the
        # exact images shown by this reading instead of following mutable files.
        copied: dict[str, Any] = {}
        total_bytes = 0
        output = []
        for page in pages:
            snapshot = []
            for item in page:
                if isinstance(item, Comp.Image):
                    source = str(await item.convert_to_file_path())
                    if source not in copied:
                        total_bytes += (
                            await asyncio.to_thread(Path(source).stat)
                        ).st_size
                        if len(copied) >= 256 or total_bytes > 128 * 1024 * 1024:
                            raise ValueError("这份资料的图片过多，请缩小查询范围。")
                        destination = (
                            self.root
                            / "media_cache"
                            / f"kirby-qq-page-{secrets.token_hex(16)}{Path(source).suffix}"
                        )
                        await asyncio.to_thread(
                            destination.parent.mkdir, parents=True, exist_ok=True
                        )
                        await asyncio.to_thread(shutil.copyfile, source, destination)
                        copied[source] = Comp.Image.fromFileSystem(str(destination))
                    item = copied[source]
                snapshot.append(item)
            output.append(snapshot)
        return output

    def resolve_page(self, event: Any, token: str, page: int) -> ReadingSession:
        session = self.readings.get(token)
        if session is None or session.expires <= time.monotonic():
            self.readings.pop(token, None)
            raise ValueError("这份阅读内容已过期，请重新执行原来的查询或图鉴命令。")
        if session.owner != self._owner(event) or session.scope != self._scope(event):
            raise ValueError("请使用你自己消息下方的翻页按钮。")
        if not 1 <= page <= len(session.pages):
            raise ValueError("没有这一页，请使用消息下方的翻页按钮。")
        return session

    @staticmethod
    def _page_actions(token: str, page: int, total: int) -> tuple[Action, ...]:
        output = []
        if page > 1:
            output.append(
                Action("上一页", f"卡比翻页 {token} {page - 1}", owner_only=True)
            )
        if page < total:
            output.append(Action("下一页", f"卡比翻页 {token} {page + 1}", True, True))
        return tuple(output)

    @staticmethod
    def _owned_id(value: Any) -> str:
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,160}", value):
            return value
        return ""

    def _load_owned(self) -> dict:
        try:
            document = json.loads(self._owned_path.read_text(encoding="utf-8"))
            return document if isinstance(document, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_owned(self, document: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = self._owned_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        temporary.replace(self._owned_path)

    async def _delete_owned(
        self, api: Any, key: str, ids: list[str], *, newly_uploaded: bool = False
    ) -> None:
        async with self._upload_lock:
            await self._delete_locked(api, key, ids, newly_uploaded=newly_uploaded)

    async def _delete_locked(
        self, api: Any, key: str, ids: list[str], *, newly_uploaded: bool = False
    ) -> int:
        document = await asyncio.to_thread(self._load_owned)
        recorded = document.get(key, [])
        recorded = (
            [value for value in recorded if self._owned_id(value)]
            if isinstance(recorded, list)
            else []
        )
        resolved = 0
        for image_id in ids:
            if not self._owned_id(image_id) or (
                image_id not in recorded and not newly_uploaded
            ):
                continue
            # The sender's own reference is still held while it finishes cleanup.
            if self._active_owned[(key, image_id)] > (1 if newly_uploaded else 0):
                continue
            try:
                await _request(
                    api,
                    _route(
                        "DELETE",
                        "/v2/media-images/{image_id}/delete",
                        image_id=image_id,
                    ),
                )
            except (RuntimeError, aiohttp.ClientError, OSError, ValueError) as exc:
                # Deleting an already missing/expired plugin image is complete.
                if getattr(exc, "code", 0) not in {40035008, 40035009}:
                    logger.warning(
                        "[kirby_catalog] QQ 临时图片清理待重试: %s", type(exc).__name__
                    )
                    if image_id not in recorded:
                        recorded.append(image_id)
                    if isinstance(
                        exc, (TimeoutError, aiohttp.ClientConnectionError)
                    ) or (getattr(exc, "status", 0) in {401, 403, 429}):
                        break
                    continue
            if image_id in recorded:
                recorded.remove(image_id)
            resolved += 1
        document[key] = recorded
        try:
            await asyncio.to_thread(self._save_owned, document)
        except OSError as exc:
            logger.warning(
                "[kirby_catalog] QQ 素材清理记录保存失败: %s", type(exc).__name__
            )
        return resolved

    async def _reclaim_storage_locked(
        self, api: Any, key: str, *, full: bool = False
    ) -> int:
        document = await asyncio.to_thread(self._load_owned)
        recorded = document.get(key, [])
        if not isinstance(recorded, list):
            return 0
        candidates = [
            image_id
            for value in recorded
            if (image_id := self._owned_id(value))
            and not self._active_owned[(key, image_id)]
        ]
        if not candidates:
            return 0

        now = time.monotonic()
        if not full and now >= self._quota_checked_at.get(key, 0):
            self._quota_checked_at[key] = now + MEDIA_QUOTA_CHECK_INTERVAL
            try:
                listing = await _request(api, _route("GET", "/v2/media-images"))
                # QQ reports total usage, but ownership comes from our registry.
                total = listing.get("total") if isinstance(listing, dict) else None
                if isinstance(total, str) and re.fullmatch(r"[0-9]{1,20}", total):
                    total = int(total)
                full = type(total) is int and total >= MEDIA_CLEANUP_THRESHOLD
            except (RuntimeError, aiohttp.ClientError, OSError, ValueError) as exc:
                logger.warning(
                    "[kirby_catalog] QQ 素材用量查询失败: %s", type(exc).__name__
                )
        return await self._delete_locked(
            api, key, candidates if full else candidates[:1]
        )

    async def _upload_request_locked(
        self, api: Any, key: str, route: Any, payload: dict
    ) -> Any:
        try:
            return await _request(api, route, json=payload)
        except APIError as exc:
            if exc.code != MEDIA_QUOTA_ERROR:
                raise
            if not await self._reclaim_storage_locked(api, key, full=True):
                raise
        return await _request(api, route, json=payload)

    async def _cleanup(
        self, api: Any, key: str, ids: list[str], *, newly_uploaded: bool = False
    ) -> None:
        try:
            await self._delete_owned(api, key, ids, newly_uploaded=newly_uploaded)
        except (RuntimeError, aiohttp.ClientError, OSError, ValueError) as exc:
            # Cleanup must never mask an already delivered message receipt.
            logger.warning(
                "[kirby_catalog] QQ 临时图片清理记录暂不可用: %s", type(exc).__name__
            )

    @staticmethod
    def _image_data(path: str) -> tuple[bytes, str, str, int, int]:
        source = Path(path)
        if source.stat().st_size > 10 * 1024 * 1024:
            raise ValueError("QQ Markdown images must be at most 10 MiB")
        data = source.read_bytes()
        if len(data) > 10 * 1024 * 1024:
            raise ValueError("QQ Markdown images must be at most 10 MiB")
        with Image.open(BytesIO(data)) as image:
            kind, width, height = image.format, image.width, image.height
            image.verify()
        formats = {
            "PNG": ("png", "image/png"),
            "JPEG": ("jpg", "image/jpeg"),
            "GIF": ("gif", "image/gif"),
            "WEBP": ("webp", "image/webp"),
        }
        if kind not in formats:
            raise ValueError("Unsupported QQ Markdown image format")
        extension, mime = formats[kind]
        return data, extension, mime, width, height

    async def _upload_external(
        self, event: Any, image: Comp.Image
    ) -> tuple[str, int, int]:
        path = await image.convert_to_file_path()
        data, extension, mime, width, height = await asyncio.to_thread(
            self._image_data, path
        )
        url = await upload_imgbed_image(self._context, event, data, extension, mime)
        return url, width, height

    async def _upload(
        self, event: Any, image: Any, owned: list[str]
    ) -> tuple[str, int, int]:
        api = event.bot.api
        path = await image.convert_to_file_path()
        data, extension, mime, width, height = await asyncio.to_thread(
            self._image_data, path
        )
        md5 = hashlib.md5(data).hexdigest()
        key = bot_key(event)
        async with self._upload_lock:
            await self._reclaim_storage_locked(api, key)
            prepared = await self._upload_request_locked(
                api,
                key,
                _route("POST", "/v2/media-images/prepare"),
                {
                    "file_name": f"kirby-catalog-{md5}.{extension}",
                    "file_size": len(data),
                    "content_type": mime,
                    "md5": md5,
                    "sha1": hashlib.sha1(data).hexdigest(),
                },
            )
        parsed = urlsplit(str(prepared["presigned_url"]))
        if (
            parsed.scheme != "https"
            or not (parsed.hostname or "").endswith(".myqcloud.com")
            or parsed.username
            or parsed.password
        ):
            raise ValueError("Invalid platform upload URL")
        # COS receives no QQ Authorization header, cookies or application secret.
        async with (
            aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30),
                cookie_jar=aiohttp.DummyCookieJar(),
            ) as http,
            http.put(
                parsed.geturl(),
                data=data,
                headers={"Content-Type": mime},
                allow_redirects=False,
            ) as response,
        ):
            response.raise_for_status()
            etag = response.headers.get("ETag", "").strip('"').lower()
            if etag != md5:
                raise ValueError("Platform upload ETag does not match the image")
        async with self._upload_lock:
            completed = await self._upload_request_locked(
                api,
                key,
                _route("POST", "/v2/media-images/complete"),
                {"upload_id": prepared["upload_id"], "md5": etag},
            )
            image_id = self._owned_id(completed.get("image_id"))
            if not image_id:
                raise ValueError("Missing platform image identity")
            owned.append(image_id)
            self._active_owned[(key, image_id)] += 1
            document = await asyncio.to_thread(self._load_owned)
            recorded = document.get(key, [])
            document[key] = list(
                dict.fromkeys(
                    [*(recorded if isinstance(recorded, list) else []), image_id]
                )
            )
            await asyncio.to_thread(self._save_owned, document)
        url = str(completed.get("url") or "")
        if not re.fullmatch(r"qqbot-media://image/v1/[^\s()<>]{1,1500}", url):
            raise ValueError("Invalid platform image reference")
        return url, width, height

    @staticmethod
    async def _post(event: Any, payload: dict) -> Any:
        raw = event.message_obj.raw_message
        api = event.bot.api
        payload = dict(payload, msg_id=str(event.message_obj.message_id))
        group = str(getattr(raw, "group_openid", "") or "")
        user = str(getattr(getattr(raw, "author", None), "user_openid", "") or "")
        channel = str(getattr(raw, "channel_id", "") or "")
        if group or (user and not channel):
            payload["msg_seq"] = secrets.randbelow(10000) + 1
        else:
            payload.pop("msg_type", None)
        if group:
            route = _route(
                "POST", "/v2/groups/{group_openid}/messages", group_openid=group
            )
        elif user and not channel:
            route = _route("POST", "/v2/users/{openid}/messages", openid=user)
        elif getattr(raw, "guild_id", "") and type(raw).__name__.endswith(
            "DirectMessage"
        ):
            route = _route("POST", "/dms/{guild_id}/messages", guild_id=raw.guild_id)
        elif channel:
            route = _route(
                "POST", "/channels/{channel_id}/messages", channel_id=channel
            )
        else:
            raise ValueError("Unsupported QQ message destination")
        response = await _request(api, route, json=payload)
        if not response:
            raise RuntimeError("QQ message API returned no receipt")
        event._has_send_oper = True
        return response

    @staticmethod
    def _markdown(
        view: Presentation,
        components: list[Any],
        images: dict[int, tuple[str, int, int]],
        page: int,
        total: int,
        *,
        card_display_width: int = 240,
        card_display_height: int = 420,
        image_display_width: int = 480,
        image_display_height: int = 420,
    ) -> str:
        lines = []
        if view.intro:
            lines.append(view.intro)
        if total > 1:
            lines.append(f"**第 {page} / {total} 页**")
        for index, component in enumerate(components):
            if isinstance(component, Comp.Plain):
                if not view.replace_caption:
                    lines.append(
                        paragraph_markdown(component.text)
                        if view.paragraphs
                        else escape(component.text).replace("\n", "  \n")
                    )
            elif index in images:
                url, width, height = images[index]
                if view.card_image:
                    max_width, max_height = card_display_width, card_display_height
                else:
                    max_width, max_height = image_display_width, image_display_height
                scale = min(1, max_width / width, max_height / height)
                printed_width = max(1, round(width * scale))
                printed_height = max(1, round(height * scale))
                label = "盟友卡牌" if view.card_image else "图片"
                lines.append(
                    f"![{label} #{printed_width}px #{printed_height}px]({url})"
                )
        if view.summary:
            if not view.replace_caption:
                lines.append("***")
            lines.append(view.summary)
        return "\n\n".join(lines)

    async def _attachment(self, event: Any, image: Any, text: str) -> str:
        raw = event.message_obj.raw_message
        group = str(getattr(raw, "group_openid", "") or "")
        user = str(getattr(getattr(raw, "author", None), "user_openid", "") or "")
        if group or (user and not getattr(raw, "channel_id", "")):
            routing = {"group_openid": group} if group else {"openid": user}
            media = await event.upload_group_and_c2c_image(
                await image.convert_to_base64(), 1, **routing
            )
            response = await self._post(
                event, {"msg_type": 7, "content": text or None, "media": media}
            )
        else:
            path = await image.convert_to_file_path()
            # SDK handles channel multipart binary uploads (not JSON paths).
            kwargs = {
                "content": text or None,
                "file_image": path,
                "msg_id": str(event.message_obj.message_id),
            }
            if getattr(raw, "guild_id", "") and type(raw).__name__.endswith(
                "DirectMessage"
            ):
                response = await event.bot.api.post_dms(guild_id=raw.guild_id, **kwargs)
            else:
                response = await event.bot.api.post_message(
                    channel_id=raw.channel_id, **kwargs
                )
            if not response:
                raise RuntimeError("QQ image API returned no receipt")
            event._has_send_oper = True
        return _response_id(response)

    async def _post_markdown(
        self,
        event: Any,
        body: str,
        *,
        keys: dict | None,
        commands: str,
        template: str,
        template_key: str,
        verify_images: bool,
        stage: str,
    ) -> tuple[str | None, int]:
        if commands:
            body = "\n\n".join(
                filter(None, (body, escape(commands).replace("\n", "  \n")))
            )
        if template:
            markdown = {
                "custom_template_id": template,
                "params": [{"key": template_key, "values": [body]}],
            }
        else:
            markdown = {"content": body}
        if verify_images:
            markdown["force_verify_image_resource"] = True
        payload = {"msg_type": 2, "markdown": markdown}
        if keys:
            payload["keyboard"] = keys
        try:
            return _response_id(await self._post(event, payload)), 0
        except (RuntimeError, aiohttp.ClientError, OSError) as exc:
            code = exc.code if isinstance(exc, APIError) else 0
            rejected = _rejected(exc)
            logger.warning(
                "[kirby_catalog] QQ Markdown %s，阶段=%s，按钮=%s，%s",
                "被拒绝" if rejected else "发送未确认",
                stage,
                bool(keys),
                _failure_detail(exc),
            )
            if not rejected or code in TERMINAL_MESSAGE_ERRORS:
                raise
            return None, code

    async def send(
        self,
        event: Any,
        components: list[Any],
        view: Presentation | None = None,
        *,
        image_delivery: str = QQ_IMAGE_STORAGE,
        markdown_mode: str = "原生 Markdown",
        markdown_template: str = "",
        template_key: str = "content",
        buttons_enabled: bool = True,
        keyboard_template: str = "",
        card_display_width: int = 240,
        card_display_height: int = 420,
        image_display_width: int = 480,
        image_display_height: int = 420,
        page: int = 1,
        token: str = "",
    ) -> list[str] | None:
        if not is_official(event) or not callable(
            getattr(
                getattr(getattr(event, "bot", None), "api", None),
                "post_group_message",
                None,
            )
        ):
            return None
        flattened = flatten(components)
        if flattened is None:
            return None
        view = view or Presentation(
            actions=(
                Action("今日盟友", "今日盟友", True),
                Action("我的图鉴", "我的盟友图鉴"),
                Action("使用帮助", "盟友帮助"),
            )
        )
        if token:
            reading = self.resolve_page(event, token, page)
            pages, view = reading.pages, reading.view
        else:
            pages = pages_for(flattened)
            if not pages:
                return None
            if len(pages) > 1:
                pages = await self._snapshot_pages(pages)
                token = self.cache_pages(event, pages, view)
        current = pages[page - 1]
        page_actions = self._page_actions(token, page, len(pages)) if token else ()
        actions = (*page_actions, *view.actions)
        keys = (
            keyboard(actions, self._owner(event), keyboard_template)
            if buttons_enabled
            else None
        )
        commands = fallback_commands(actions)
        template = markdown_template if markdown_mode == "模板 Markdown" else ""
        external = image_delivery == IMGBED_IMAGE_LINK
        image_indexes = [
            index
            for index, component in enumerate(current)
            if isinstance(component, Comp.Image)
        ]
        raw = event.message_obj.raw_message
        group = getattr(raw, "group_openid", "")
        user = getattr(getattr(raw, "author", None), "user_openid", "")
        verify_external = bool(group or (user and not getattr(raw, "channel_id", "")))

        async def markdown_result(
            references: dict[int, tuple[str, int, int]],
            stage: str,
            *,
            verify: bool = False,
            notice: str = "",
            keep_buttons: bool = False,
        ) -> str | None:
            body = self._markdown(
                view,
                current,
                references,
                page,
                len(pages),
                card_display_width=card_display_width,
                card_display_height=card_display_height,
                image_display_width=image_display_width,
                image_display_height=image_display_height,
            )
            if notice:
                body = "\n\n".join(filter(None, (body, notice)))
            receipt, code = await self._post_markdown(
                event,
                body,
                keys=keys,
                commands=commands if not keys or keyboard_template else "",
                template=template,
                template_key=template_key,
                verify_images=verify,
                stage=stage,
            )
            if (
                receipt is None
                and keys
                and code not in IMAGE_REFERENCE_ERRORS
                and (not keep_buttons or code == KEYBOARD_LIMIT_ERROR)
            ):
                logger.warning(
                    "[kirby_catalog] QQ Markdown 回退为手动指令，阶段=%s", stage
                )
                receipt, _ = await self._post_markdown(
                    event,
                    body,
                    keys=None,
                    commands=commands,
                    template=template,
                    template_key=template_key,
                    verify_images=verify,
                    stage=stage,
                )
            return receipt

        # Bound in-flight uploads without making unrelated users wait for all
        # message sends. Serialize material API updates with the registry.
        async with self._slots:
            api = event.bot.api
            key = bot_key(event)
            owned: list[str] = []
            receipts: list[str] = []
            attached: set[int] = set()

            async def upload_references(
                use_external: bool,
            ) -> dict[int, tuple[str, int, int]]:
                references = {}
                for index in image_indexes:
                    try:
                        if use_external:
                            references[index] = await self._upload_external(
                                event, current[index]
                            )
                        else:
                            references[index] = await self._upload(
                                event, current[index], owned
                            )
                    except (
                        RuntimeError,
                        aiohttp.ClientError,
                        OSError,
                        ValueError,
                        KeyError,
                        TypeError,
                        Image.DecompressionBombError,
                    ) as exc:
                        logger.warning(
                            "[kirby_catalog] QQ Markdown %s图片上传失败，%s",
                            "图床" if use_external else "官方素材",
                            _failure_detail(exc),
                        )
                return references

            async def send_attachments(indexes: list[int]) -> None:
                for index in indexes:
                    logger.warning("[kirby_catalog] QQ 图片改用独立附件发送")
                    attached.add(index)
                    try:
                        receipts.append(
                            await self._attachment(event, current[index], "")
                        )
                    except (
                        RuntimeError,
                        aiohttp.ClientError,
                        OSError,
                        ValueError,
                    ) as exc:
                        logger.warning(
                            "[kirby_catalog] QQ 图片附件发送失败或未确认，%s",
                            _failure_detail(exc),
                        )

            try:
                references = await upload_references(external)
                receipt = None
                if external and image_indexes:
                    if references:
                        receipt = await markdown_result(
                            references,
                            "图床外链",
                            verify=verify_external,
                            keep_buttons=True,
                        )
                    if receipt is None:
                        logger.warning(
                            "[kirby_catalog] QQ 图床外链不可用，改用官方素材内嵌并保留 Markdown"
                        )
                        references = await upload_references(False)
                        if references:
                            receipt = await markdown_result(
                                references, "官方素材内嵌回退"
                            )
                    if receipt is None:
                        logger.warning(
                            "[kirby_catalog] QQ 图片无法内嵌，保留 Markdown 和按钮并尝试独立图片"
                        )
                        receipt = await markdown_result(
                            {}, "无图 Markdown 回退", notice="图片无法内嵌。"
                        )
                        if receipt is not None:
                            receipts.append(receipt)
                            await send_attachments(image_indexes)
                            return receipts
                else:
                    await send_attachments(
                        [index for index in image_indexes if index not in references]
                    )
                    receipt = await markdown_result(
                        references, "官方素材" if image_indexes else "正文"
                    )
                if receipt is not None:
                    receipts.append(receipt)
                    return receipts

                logger.warning("[kirby_catalog] QQ Markdown 回退为纯文本")
                await send_attachments(
                    [index for index in image_indexes if index not in attached]
                )
                raw_text = "\n".join(
                    str(item.text) for item in current if isinstance(item, Comp.Plain)
                )
                plain = "\n\n".join(
                    filter(
                        None,
                        (
                            plain_markdown(view.intro),
                            "" if view.replace_caption else raw_text,
                            plain_markdown(view.summary),
                        ),
                    )
                )
                if len(pages) > 1:
                    plain = f"第 {page}/{len(pages)} 页\n" + plain
                if commands:
                    plain += "\n" + commands
                try:
                    response = await self._post(
                        event, {"msg_type": 0, "content": plain or view.heading}
                    )
                except (RuntimeError, aiohttp.ClientError, OSError) as exc:
                    logger.warning(
                        "[kirby_catalog] QQ 纯文本回退发送失败或未确认，%s",
                        _failure_detail(exc),
                    )
                    raise
                receipts.append(_response_id(response))
                return receipts
            finally:
                if owned:
                    try:
                        await self._cleanup(api, key, owned, newly_uploaded=True)
                    finally:
                        for image_id in owned:
                            active_key = (key, image_id)
                            self._active_owned[active_key] -= 1
                            if self._active_owned[active_key] <= 0:
                                self._active_owned.pop(active_key, None)
