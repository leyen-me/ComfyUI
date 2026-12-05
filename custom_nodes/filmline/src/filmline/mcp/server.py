"""MCP 服务装配：工具定义 + 产物下载路由。

工具只做参数校验和转发，真正的生成状态都在 ``ImageRunner`` 里；
产物文件通过 ``/files/{task_id}/{filename}`` 暴露，远程 agent 直接下载。
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import aiohttp
from mcp.server.fastmcp import FastMCP, Image
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse

from .. import __version__, generation
from ..errors import AppError
from . import config
from .jobs import STATUS_QUEUED, STATUS_RUNNING, JobStore
from .runner import ImageRunner

_LOG = logging.getLogger("filmline.mcp")

TASK_ID_RE = re.compile(r"^img_[0-9a-f]{12}$")
FILE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

INSTRUCTIONS = """\
Qwen-Image-2.1 文生图 / 参考图编辑服务。生成是异步的：
1. 调 generate_image（纯文生图）或 edit_image（带参考图编辑）拿到 task_id；
2. 每隔 10–20 秒调 get_task 轮询，直到 status 变成 succeeded / failed / canceled；
3. succeeded 后 images[].url 可直接下载，get_image 也能取回图片内容本身。
排在前面的任务越多等得越久；1K 单张约 30–90 秒，2K 会明显更慢。
"""


def _error(exc: AppError) -> ToolError:
    return ToolError(f"[{exc.code}] {exc.message}")


def _build_runner() -> ImageRunner:
    return ImageRunner(
        store=JobStore(keep=config.keep_tasks()),
        timeout=config.image_timeout(),
        max_queue=config.max_queue(),
        ref_limit=config.max_ref_images(),
        ref_bytes=config.max_ref_bytes(),
        work_dir=config.work_dir(),
        comfy_url=config.comfy_url(),
    )


async def _comfy_status() -> dict:
    url = config.comfy_url()
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=3)
        ) as session:
            async with session.get(f"{url}/system_stats") as response:
                if response.status != 200:
                    return {"available": False, "error": f"HTTP {response.status}"}
                stats = await response.json(content_type=None)
    except Exception as error:  # noqa: BLE001 - 探测失败统一降级
        return {"available": False, "error": str(error)}

    devices = stats.get("devices") or []
    gpu = devices[0] if devices else {}
    return {
        "available": True,
        "comfyui": stats.get("system", {}).get("comfyui_version"),
        "gpu": gpu.get("name"),
        "vram_total_mb": round((gpu.get("vram_total") or 0) / (1024 * 1024)),
        "vram_free_mb": round((gpu.get("vram_free") or 0) / (1024 * 1024)),
    }


def build_server() -> FastMCP:
    mcp = FastMCP(
        name="qwen-image",
        instructions=INSTRUCTIONS,
        host=config.host(),
        port=config.port(),
        # 服务给内网其它机器用，Host 头是 IP:端口，必须关掉 DNS rebinding 校验
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        # 参考图以 base64 走 JSON-RPC，2K PNG 可达数 MB，默认 4MB 不够
        max_request_body_size=64 * 1024 * 1024,
        # 任务状态在进程内，不依赖 MCP 会话；无状态更稳，也避免客户端断连后的 SSE 噪声
        stateless_http=True,
    )
    runner = _build_runner()
    store = runner.store
    base_url = config.public_base_url()

    @mcp.tool()
    async def generate_image(
        prompt: str,
        size: str = "1:1",
        resolution: str = "1k",
        count: int = 1,
        seed: int | None = None,
    ) -> dict:
        """提交一次纯文生图任务，立即返回 task_id（不等生成完成）。

        prompt: 中文或英文提示词，写得越具体越好。
        size: 画面比例，16:9 / 9:16 / 1:1。
        resolution: 分辨率档位，1k（约 720p–1024）或 2k（原生 2K，慢但细节多）。
        count: 生成张数 1–4，同一提示词会得到不同种子。
        seed: 固定种子以便复现；不传则随机。
        """
        try:
            job = await runner.submit(
                prompt=prompt,
                size=size,
                tier=resolution,
                count=count,
                seed=seed,
                refs=None,
            )
        except AppError as error:
            raise _error(error) from error
        payload = job.to_dict(base_url=base_url, queue_position=store.queue_position(job))
        payload["next"] = f"轮询 get_task(task_id='{job.id}')"
        return payload

    @mcp.tool()
    async def edit_image(
        prompt: str,
        images: list[str],
        size: str = "1:1",
        resolution: str = "1k",
        seed: int | None = None,
    ) -> dict:
        """提交一次参考图编辑任务（改风格/换背景/多图融合等），立即返回 task_id。

        images: 参考图列表，最多 10 张；每项可以是 http(s) URL、data URI 或裸 base64。
                第 1 张是主图（编辑目标），其余作为视觉参考。
        prompt: 描述希望怎么改，例如“把背景换成雨夜霓虹街道，保持人物不变”。
        其余参数同 generate_image；带参考图时只能出 1 张。
        """
        try:
            job = await runner.submit(
                prompt=prompt,
                size=size,
                tier=resolution,
                count=1,
                seed=seed,
                refs=list(images or []),
            )
        except AppError as error:
            raise _error(error) from error
        payload = job.to_dict(base_url=base_url, queue_position=store.queue_position(job))
        payload["next"] = f"轮询 get_task(task_id='{job.id}')"
        return payload

    @mcp.tool()
    async def get_task(task_id: str) -> dict:
        """查询任务状态；succeeded 时返回图片 URL、尺寸与耗时。"""
        job = store.get(task_id)
        if job is None:
            raise ToolError(f"[not_found] 没有这个任务: {task_id}")
        payload = job.to_dict(base_url=base_url, queue_position=store.queue_position(job))
        if job.status == STATUS_QUEUED:
            payload["next"] = "仍在排队，10–20 秒后再查"
        elif job.status == STATUS_RUNNING:
            payload["next"] = "正在生成，10–20 秒后再查"
        else:
            payload["next"] = None
        return payload

    @mcp.tool()
    async def get_image(task_id: str, index: int = 1) -> list:
        """直接取回生成好的图片内容（供支持图片的客户端展示）。"""
        job = store.get(task_id)
        if job is None:
            raise ToolError(f"[not_found] 没有这个任务: {task_id}")
        if not job.images:
            raise ToolError(f"[not_ready] 任务当前状态是 {job.status}，还没有图片")
        if not 1 <= index <= len(job.images):
            raise ToolError(f"[invalid_argument] index 必须在 1–{len(job.images)} 之间")
        record = job.images[index - 1]
        path = config.work_dir() / job.id / record.saved_name
        if not path.is_file():
            raise ToolError(f"[not_found] 产物文件已不存在: {record.saved_name}")
        return [Image(path=path)]

    @mcp.tool()
    async def list_tasks(limit: int = 10, status: str | None = None) -> dict:
        """列出最近的任务；status 可过滤 queued / running / succeeded / failed / canceled。"""
        jobs = store.list(limit=limit, status=status)
        return {
            "tasks": [
                job.to_dict(base_url=base_url, queue_position=store.queue_position(job))
                for job in jobs
            ],
            "pending": store.pending_count(),
        }

    @mcp.tool()
    async def cancel_task(task_id: str) -> dict:
        """取消排队中或正在生成的任务。"""
        job = store.get(task_id)
        if job is None:
            raise ToolError(f"[not_found] 没有这个任务: {task_id}")
        canceled = await runner.cancel(job)
        return {"task_id": task_id, "canceled": canceled, "status": job.status}

    @mcp.tool()
    async def capabilities() -> dict:
        """服务能力与当前负载：可用比例/档位、单卡状态、排队情况。"""
        comfy = await _comfy_status()
        return {
            "service": "qwen-image-mcp",
            "version": __version__,
            "model": generation.IMAGE_MODEL,
            "text_encoder": generation.IMAGE_CLIP,
            "vae": generation.IMAGE_VAE,
            "steps": generation.IMAGE_STEPS,
            "cfg": generation.IMAGE_CFG,
            "sizes": list(generation.IMAGE_RATIOS),
            "resolutions": {
                tier: {size: {"width": w, "height": h} for size, (w, h) in sizes.items()}
                for tier, sizes in generation.IMAGE_TIERS.items()
            },
            "limits": {
                "count": [1, 4],
                "ref_images": generation.MAX_IMAGE_REFS,
                "ref_bytes": config.max_ref_bytes(),
                "max_queue": config.max_queue(),
                "timeout_seconds": config.image_timeout(),
            },
            "comfyui": comfy,
            "pending": store.pending_count(),
            "base_url": base_url,
        }

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        return JSONResponse(
            {
                "ok": True,
                "service": "qwen-image-mcp",
                "version": __version__,
                "pending": store.pending_count(),
                "base_url": base_url,
                "comfyui": (await _comfy_status()).get("available", False),
            }
        )

    @mcp.custom_route("/files/{task_id}/{filename}", methods=["GET"])
    async def download(request: Request) -> FileResponse | JSONResponse:
        task_id = request.path_params["task_id"]
        filename = request.path_params["filename"]
        if not TASK_ID_RE.match(task_id) or not FILE_NAME_RE.match(filename):
            return JSONResponse({"ok": False, "error": "非法路径"}, status_code=400)
        path: Path = config.work_dir() / task_id / filename
        if not path.is_file():
            return JSONResponse({"ok": False, "error": "文件不存在"}, status_code=404)
        return FileResponse(
            path,
            media_type="image/png" if filename.lower().endswith(".png") else None,
            filename=filename,
        )

    return mcp
