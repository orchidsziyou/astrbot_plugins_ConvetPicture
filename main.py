import asyncio
import base64
import json
from pathlib import Path

import aiohttp
from aiocqhttp.exceptions import Error as OneBotError
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.platform import MessageType
from astrbot.core.star.filter.permission import PermissionType
from yarl import URL

BLOCKLIST = Path("./data/plugins/astrbot_plugins_ConvetPicture/blocklist.json")
MAX_BYTES = 20 * 1024 * 1024
TIMEOUT = 20


class DownloadError(Exception):
    """链接不可用，可尝试通过图片 ID 取回文件。"""


class ConversionError(Exception):
    """可直接向用户展示的错误，不包含路径、签名 URL 或协议端原始响应。"""


def _extension(header: bytes) -> str:
    if header.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if header.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return ".webp"
    if header.startswith(b"BM"):
        return ".bmp"
    raise ConversionError("未识别到支持的图片格式，请重新发送原图。")


def _local_image(path: Path) -> tuple[str, str]:
    if not path.is_absolute() or not path.is_file():
        raise OSError("OneBot file not mounted")
    with path.open("rb") as image:
        suffix = _extension(image.read(12))
    return path.as_uri(), suffix


def _cdn_url(raw: str) -> URL | None:
    try:
        url = URL(raw, encoded=True)
        host = (url.raw_host or "").lower()
        if (
            url.scheme in ("http", "https")
            and url.user is None
            and url.is_default_port()
            and (
                host == "multimedia.nt.qq.com.cn"
                or host.endswith((".qq.com", ".qpic.cn", ".gtimg.cn"))
            )
        ):
            return url
    except ValueError:
        pass
    return None


async def _download(url: URL) -> tuple[str, str]:
    timeout = aiohttp.ClientTimeout(total=TIMEOUT)
    async with (
        aiohttp.ClientSession(timeout=timeout) as session,
        session.get(url, allow_redirects=False) as response,
    ):
        if response.status != 200:
            raise DownloadError
        content = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            if len(content) + len(chunk) > MAX_BYTES:
                raise ConversionError("图片下载超过 20 MiB，请换用较小的图片。")
            content.extend(chunk)
    suffix = _extension(content[:12])
    encoded = base64.b64encode(content).decode("ascii")
    return "base64://" + encoded, suffix


async def _action(event, action, **params):
    call = getattr(
        getattr(getattr(event, "bot", None), "api", None), "call_action", None
    )
    if not callable(call):
        raise ConversionError("请在已连接 OneBot v11 的 QQ 会话中使用。")
    try:
        return await asyncio.wait_for(call(action, **params), timeout=TIMEOUT)
    except asyncio.TimeoutError:
        raise ConversionError(
            f"OneBot {action} 超时，请检查连接和消息发送状态。"
        ) from None
    except (OneBotError, OSError, RuntimeError) as exc:
        logger.warning(f"ConvertPicture: {action} 失败 ({type(exc).__name__})")
        raise ConversionError(
            f"OneBot {action} 失败，请检查协议端连接、权限和原消息。"
        ) from None


async def _images(event, *, reply_only=False):
    face = False
    for component in event.get_messages():
        if component.type == "Image" and not reply_only:
            return [{"file": component.file, "url": component.url}]
        if component.type == "Face":
            face = True
        if component.type != "Reply":
            continue
        result = await _action(event, "get_msg", message_id=component.id)
        segments = result.get("message") if isinstance(result, dict) else None
        if not isinstance(segments, list):
            raise ConversionError(
                "读取引用消息失败，请重新引用图片并检查 OneBot 消息数组设置。"
            )
        images = []
        for segment in segments:
            if not isinstance(segment, dict):
                continue
            kind = segment.get("type")
            data = segment.get("data")
            if kind in ("image", "mface") and isinstance(data, dict):
                images.append(data)
            elif kind == "face":
                face = True
        if images:
            return images
    # AstrBot 4.30.5 的 aiocqhttp 适配器跳过 mface，原始消息仍保留该段。
    if not reply_only and event.get_platform_name() == "aiocqhttp":
        segments = getattr(event.message_obj.raw_message, "message", None)
        if isinstance(segments, list):
            for segment in segments:
                if (
                    isinstance(segment, dict)
                    and segment.get("type") == "mface"
                    and isinstance(segment.get("data"), dict)
                ):
                    return [segment["data"]]
    if face:
        raise ConversionError("QQ 内置表情没有可提取的图片，请换用图片或表情包。")
    if reply_only:
        raise ConversionError("请回复一条图片消息使用 /rename 外显文字。")
    raise ConversionError("请回复图片发送 /转换，或随指令附上一张图片。")


def _is_link(value):
    return isinstance(value, str) and (
        "://" in value or value.strip().lower().startswith(("http:", "https:"))
    )


async def _resolve(event, data):
    # SnowLuma 的消息段和 get_image 响应都可能把完整 CDN 链接放在 file。
    # 先按字段内容分流，避免把带签名的 URL 传给 get_image 或 Path。
    tried = set()

    async def download_from(fields):
        for key in ("url", "file", "file_id"):
            url = _cdn_url(str(fields.get(key) or ""))
            if not url or url in tried:
                continue
            tried.add(url)
            try:
                return await _download(url)
            except (DownloadError, aiohttp.ClientError, asyncio.TimeoutError):
                continue
        return None

    image = await download_from(data)
    if image:
        return image

    file_id = next(
        (
            value
            for value in (data.get("file_id"), data.get("file"))
            if isinstance(value, (str, int)) and value and not _is_link(value)
        ),
        None,
    )
    if file_id and not any("/club/item/" in url.path for url in tried):
        info = await _action(event, "get_image", file_id=file_id)
        if not isinstance(info, dict):
            raise ConversionError("OneBot 未返回图片信息，请重新发送原图。")
        path = info.get("file")
        if isinstance(path, str) and path and not _is_link(path):
            try:
                return await asyncio.to_thread(_local_image, Path(path))
            except (OSError, ValueError):
                pass
        image = await download_from(info)
        if image:
            return image
        if not tried:
            raise ConversionError(
                "读不到 OneBot 图片，请检查共享目录映射或重新发送带 QQ 链接的图片。"
            )
    if tried:
        raise ConversionError("QQ 图片链接失效、下载失败或超时，请检查网络并重新发送。")
    raise ConversionError("消息缺少图片 ID 或可用的 QQ 链接，请重新发送原图。")


async def _send(event, kind, data):
    message = [{"type": kind, "data": data}]
    if event.get_message_type() == MessageType.GROUP_MESSAGE:
        await _action(
            event, "send_group_msg", group_id=event.get_group_id(), message=message
        )
    elif event.get_message_type() == MessageType.FRIEND_MESSAGE:
        await _action(
            event, "send_private_msg", user_id=event.get_sender_id(), message=message
        )
    else:
        raise ConversionError("请在 QQ 群聊或私聊中使用。")


def _skip_default_llm(event):
    # AstrBot 4.30.5 ProcessStage 在 not event.call_llm 时进入默认 LLM。
    # True 仅跳过本事件的默认请求，不终止其他插件的事件传播。
    event.should_call_llm(True)


def _blocked_groups():
    try:
        groups = json.loads(BLOCKLIST.read_text(encoding="utf-8"))["group_id"]
        if not isinstance(groups, list):
            raise TypeError
        return {str(group) for group in groups}
    except FileNotFoundError:
        return set()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ConversionError(
            "黑名单读取失败，请管理员检查 blocklist.json 的格式和权限。"
        ) from exc


def _change_block(event, add):
    if event.get_message_type() != MessageType.GROUP_MESSAGE:
        return "请在群组中管理黑名单。"
    group = str(event.get_group_id())
    try:
        groups = _blocked_groups()
        if (group in groups) == add:
            return "该群组已添加" if add else "该群组未添加"
        if add:
            groups.add(group)
        else:
            groups.remove(group)
        BLOCKLIST.parent.mkdir(parents=True, exist_ok=True)
        temp = BLOCKLIST.with_suffix(".json.tmp")
        temp.write_text(
            json.dumps({"group_id": sorted(groups)}, indent=2), encoding="utf-8"
        )
        temp.replace(BLOCKLIST)
    except ConversionError as exc:
        return str(exc)
    except OSError:
        return "黑名单保存失败，请检查插件目录写入权限。"
    return "添加成功" if add else "删除成功"


@register(
    "ConvertPicture",
    "orchidsziyou",
    "通过 OneBot v11 提取 QQ 图片和表情包，保留原格式，支持修改图片外显",
    "1.3",
)
class MyPlugin(Star):
    def __init__(self, context: Context):
        super().__init__(context)

    @filter.command("转换")
    async def convert_command(self, event: AstrMessageEvent):
        """将第一张图片作为原格式文件发回。"""
        _skip_default_llm(event)
        try:
            if (
                event.get_message_type() == MessageType.GROUP_MESSAGE
                and str(event.get_group_id()) in _blocked_groups()
            ):
                raise ConversionError("该群聊已禁止使用该功能，请私聊使用")
            images = await _images(event)
            source, suffix = await _resolve(event, images[0])
            await _send(event, "file", {"file": source, "name": "图片" + suffix})
        except ConversionError as exc:
            yield event.plain_result(str(exc))

    @filter.command_group("convert")
    async def convert_command_group(self, event: AstrMessageEvent): ...

    @filter.permission_type(PermissionType.ADMIN)
    @convert_command_group.command("addblock")
    async def addblock(self, event: AstrMessageEvent):
        """禁止本群转换图片。"""
        _skip_default_llm(event)
        yield event.plain_result(_change_block(event, True))

    @filter.permission_type(PermissionType.ADMIN)
    @convert_command_group.command("delblock")
    async def delblock(self, event: AstrMessageEvent):
        """恢复本群转换图片。"""
        _skip_default_llm(event)
        yield event.plain_result(_change_block(event, False))

    @filter.command("rename")
    async def rename(self, event: AstrMessageEvent, thumb: str = ""):
        """修改引用图片的聊天列表外显。"""
        _skip_default_llm(event)
        text = thumb.strip().removeprefix("[").removesuffix("]").strip()
        if not text:
            yield event.plain_result("请输入要外显的内容，例如 /rename 开心")
            return
        summary = f"[{text}]"
        try:
            for data in await _images(event, reply_only=True):
                if "/club/item/" in str(data.get("url")):
                    raise ConversionError("订阅表情不支持修改外显，请使用 /转换 保存。")
                source, _ = await _resolve(event, data)
                await _send(
                    event,
                    "image",
                    {
                        "file": source,
                        "thumb": summary,
                        "summary": summary,
                        "sub_type": 0,
                    },
                )
        except ConversionError as exc:
            yield event.plain_result(str(exc))
