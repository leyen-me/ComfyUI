"""生成任务执行器：提交到 ComfyUI、等待完成、落盘产物。

同一时刻只跑一个任务（单卡显存有限，并发只会互相 OOM），
其余任务在进程内排队；调用方拿到 task_id 后轮询 ``get_task``。
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from pathlib import Path

from .. import generation
from ..errors import AppError, InvalidArgument, ServiceUnavailable
from . import config
from .jobs import (
    STATUS_CANCELED,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    ImageRecord,
    Job,
    JobStore,
    new_task_id,
    png_size,
)
from .refs import prepare_references

_LOG = logging.getLogger("filmline.mcp")


def _validate_size(size: str) -> str:
    if size not in generation.IMAGE_RATIOS:
        raise InvalidArgument(f"size 只支持: {' / '.join(generation.IMAGE_RATIOS)}")
    return size


def _validate_tier(tier: str) -> str:
    if tier not in generation.IMAGE_TIERS:
        raise InvalidArgument(f"resolution 只支持: {' / '.join(generation.IMAGE_TIERS)}")
    return tier


def _validate_seed(seed: int | None) -> int:
    if seed is None:
        return random.randint(0, 2**31 - 1)
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= 2**31 - 1:
        raise InvalidArgument("seed 必须是 0–2147483647 的整数")
    return seed


class ImageRunner:
    def __init__(
        self,
        *,
        store: JobStore,
        timeout: float,
        max_queue: int,
        ref_limit: int,
        ref_bytes: int,
        work_dir: Path,
        comfy_url: str,
    ) -> None:
        self._store = store
        self._timeout = timeout
        self._max_queue = max_queue
        self._ref_limit = ref_limit
        self._ref_bytes = ref_bytes
        self._work_dir = work_dir
        self._comfy_url = comfy_url
        self._slot = asyncio.Semaphore(1)
        self._running: dict[str, asyncio.Task] = {}

    @property
    def store(self) -> JobStore:
        return self._store

    async def submit(
        self,
        *,
        prompt: str,
        size: str,
        tier: str,
        count: int,
        seed: int | None,
        refs: list[str] | None = None,
    ) -> Job:
        if not isinstance(prompt, str) or not prompt.strip():
            raise InvalidArgument("prompt 不能为空")
        size = _validate_size(size)
        tier = _validate_tier(tier)
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 4:
            raise InvalidArgument("count 必须是 1–4 的整数")
        refs = refs or []
        if refs and count != 1:
            raise InvalidArgument("带参考图（edit）时 count 必须为 1")
        if len(refs) > self._ref_limit:
            raise InvalidArgument(f"参考图最多 {self._ref_limit} 张")
        if self._store.pending_count() >= self._max_queue:
            raise ServiceUnavailable(
                f"排队已满（{self._max_queue} 个任务），请稍后重试"
            )

        width, height = generation.image_dimensions(size, tier)
        job = Job(
            id=new_task_id(),
            kind="edit" if refs else "generate",
            prompt=prompt,
            size=size,
            tier=tier,
            count=count,
            seed=_validate_seed(seed),
            width=width,
            height=height,
            refs=len(refs),
        )
        self._store.add(job)
        task = asyncio.create_task(self._run(job, refs=refs), name=f"mcp:{job.id}")
        self._running[job.id] = task
        task.add_done_callback(lambda _: self._running.pop(job.id, None))
        return job

    async def cancel(self, job: Job) -> bool:
        if job.status not in (STATUS_QUEUED, STATUS_RUNNING):
            return False
        task = self._running.get(job.id)
        if task is not None:
            task.cancel()
        if job.prompt_id:
            await generation.cancel(job.prompt_id)
        if job.status != STATUS_CANCELED:
            job.status = STATUS_CANCELED
            job.finished_at = time.time()
            job.error = "任务已取消"
        return True

    async def _run(self, job: Job, *, refs: list[str]) -> None:
        try:
            async with self._slot:
                if job.status == STATUS_CANCELED:
                    return
                job.status = STATUS_RUNNING
                job.started_at = time.time()

                names = await prepare_references(
                    refs,
                    comfy_url=self._comfy_url,
                    limit=self._ref_limit,
                    max_bytes=self._ref_bytes,
                )
                workflow = generation.image_workflow(
                    prompt=job.prompt,
                    size=job.size,
                    count=job.count,
                    tier=job.tier,
                    seed=job.seed,
                    refs=names,
                    ref_loader="input",
                    prefix="mcp/qwen-image",
                )
                job.prompt_id = await generation.submit(workflow)
                products, seconds = await generation.collect(
                    job.prompt_id, kind="image", timeout=self._timeout
                )
                job.comfy_seconds = seconds
                job.images = await asyncio.to_thread(self._save, job, products)
                job.status = STATUS_SUCCEEDED
        except asyncio.CancelledError:
            job.status = STATUS_CANCELED
            job.error = "任务已取消"
            raise
        except AppError as error:
            job.status = STATUS_FAILED
            job.error = error.message
            _LOG.warning("任务 %s 失败: %s", job.id, error.message)
        except Exception:
            job.status = STATUS_FAILED
            job.error = "生成失败，详见服务日志"
            _LOG.exception("任务 %s 异常", job.id)
        finally:
            if job.status == STATUS_SUCCEEDED:
                job.finished_at = time.time()
            elif job.finished_at is None:
                job.finished_at = time.time()

    def _save(self, job: Job, products: list[generation.Product]) -> list[ImageRecord]:
        target = self._work_dir / job.id
        target.mkdir(parents=True, exist_ok=True)
        records: list[ImageRecord] = []
        for index, product in enumerate(products, start=1):
            saved_name = f"{index:04d}_{os.path.basename(product.filename)}"
            (target / saved_name).write_bytes(product.data)
            size = png_size(product.data)
            records.append(
                ImageRecord(
                    filename=product.filename,
                    saved_name=saved_name,
                    size_bytes=len(product.data),
                    width=size[0] if size else None,
                    height=size[1] if size else None,
                )
            )
        return records
