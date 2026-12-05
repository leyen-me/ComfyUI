"""参考图入库：远程传入的图片先落到 ComfyUI 的 input 目录，再交给 LoadImage。

MCP 的调用方在另一台机器上，没有共享文件系统，因此参考图只接受三种形态：
http(s) 链接、data URI、裸 base64。统一走 ComfyUI 的 /upload/image，
生成图使用原生 LoadImage 节点，不依赖本扩展的资产目录。
"""

from __future__ import annotations

import base64
import binascii
import uuid

import aiohttp

from ..errors import InvalidArgument, ServiceUnavailable

_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
    (b"BM", ".bmp"),
)


def _sniff_extension(data: bytes) -> str | None:
    for magic, suffix in _MAGIC:
        if data.startswith(magic):
            return suffix
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def _decode_inline(item: str) -> bytes:
    payload = item.strip()
    if payload.startswith("data:"):
        _, _, payload = payload.partition(",")
    try:
        return base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as error:
        raise InvalidArgument("参考图 base64 解码失败") from error


async def _fetch_url(session: aiohttp.ClientSession, url: str, *, max_bytes: int) -> bytes:
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=60)) as response:
            if response.status != 200:
                raise InvalidArgument(f"参考图下载失败: HTTP {response.status}")
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.content.iter_chunked(256 * 1024):
                total += len(chunk)
                if total > max_bytes:
                    raise InvalidArgument(f"参考图超过 {max_bytes // (1024 * 1024)}MB 上限")
                chunks.append(chunk)
            return b"".join(chunks)
    except aiohttp.ClientError as error:
        raise InvalidArgument(f"参考图下载失败: {error}") from error


async def _upload(
    session: aiohttp.ClientSession, comfy_url: str, *, data: bytes, suffix: str
) -> str:
    name = f"mcp_ref_{uuid.uuid4().hex[:10]}{suffix}"
    form = aiohttp.FormData()
    form.add_field("image", data, filename=name, content_type="application/octet-stream")
    form.add_field("overwrite", "true")
    form.add_field("type", "input")
    try:
        async with session.post(f"{comfy_url}/upload/image", data=form) as response:
            body = await response.json(content_type=None)
            if response.status != 200:
                raise ServiceUnavailable(f"上传参考图失败: HTTP {response.status}")
    except aiohttp.ClientError as error:
        raise ServiceUnavailable(f"无法连接 ComfyUI: {error}") from error

    uploaded = str((body or {}).get("name") or name)
    subfolder = str((body or {}).get("subfolder") or "").strip("/")
    return f"{subfolder}/{uploaded}" if subfolder else uploaded


async def prepare_references(
    items: list[str],
    *,
    comfy_url: str,
    limit: int,
    max_bytes: int,
) -> list[str]:
    """把参考图逐个送入 ComfyUI input 目录，返回 LoadImage 可用的文件名列表。"""
    if not items:
        return []
    if len(items) > limit:
        raise InvalidArgument(f"参考图最多 {limit} 张")

    names: list[str] = []
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=4)) as session:
        for index, item in enumerate(items, start=1):
            if not isinstance(item, str) or not item.strip():
                raise InvalidArgument(f"第 {index} 张参考图为空")
            if item.startswith(("http://", "https://")):
                data = await _fetch_url(session, item, max_bytes=max_bytes)
            else:
                data = _decode_inline(item)
                if len(data) > max_bytes:
                    raise InvalidArgument(
                        f"第 {index} 张参考图超过 {max_bytes // (1024 * 1024)}MB 上限"
                    )
            suffix = _sniff_extension(data)
            if suffix is None:
                raise InvalidArgument(f"第 {index} 张参考图不是可识别的图片格式")
            names.append(await _upload(session, comfy_url, data=data, suffix=suffix))
    return names
