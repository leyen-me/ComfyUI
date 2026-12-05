"""任务记录：MCP 侧的任务状态机，与 ComfyUI 的 prompt_id 解耦。

生成是异步的（提交后立刻返回 task_id），因此需要一层进程内状态；
产物文件落盘，即使服务重启也能通过 URL 继续下载。
"""

from __future__ import annotations

import struct
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_CANCELED = "canceled"
TERMINAL = (STATUS_SUCCEEDED, STATUS_FAILED, STATUS_CANCELED)


def new_task_id() -> str:
    return f"img_{uuid.uuid4().hex[:12]}"


def png_size(data: bytes) -> tuple[int, int] | None:
    """从 PNG 头里取尺寸；非 PNG 或数据不完整时返回 None。"""
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        width, height = struct.unpack(">II", data[16:24])
        return int(width), int(height)
    return None


@dataclass
class ImageRecord:
    filename: str
    saved_name: str
    size_bytes: int
    width: int | None = None
    height: int | None = None

    def to_dict(self, *, task_id: str, base_url: str) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "url": f"{base_url}/files/{task_id}/{self.saved_name}",
            "bytes": self.size_bytes,
            "width": self.width,
            "height": self.height,
        }


@dataclass
class Job:
    id: str
    kind: str
    prompt: str
    size: str
    tier: str
    count: int
    seed: int
    width: int
    height: int
    refs: int = 0
    status: str = STATUS_QUEUED
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    prompt_id: str | None = None
    comfy_seconds: float | None = None
    error: str | None = None
    images: list[ImageRecord] = field(default_factory=list)

    @property
    def elapsed(self) -> float:
        end = self.finished_at or time.time()
        return round(end - self.started_at, 1) if self.started_at else 0.0

    def to_dict(self, *, base_url: str, queue_position: int | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "task_id": self.id,
            "status": self.status,
            "kind": self.kind,
            "prompt": self.prompt,
            "size": self.size,
            "resolution": self.tier,
            "width": self.width,
            "height": self.height,
            "count": self.count,
            "seed": self.seed,
            "refs": self.refs,
            "prompt_id": self.prompt_id,
            "queue_position": queue_position,
            "elapsed_seconds": self.elapsed,
            "comfy_seconds": self.comfy_seconds,
            "error": self.error,
            "images": [
                image.to_dict(task_id=self.id, base_url=base_url) for image in self.images
            ],
        }
        if self.status == STATUS_QUEUED:
            # 排在前面的任务越多，等待越久；1K 单张约 30–90 秒，仅供调用方估算
            payload["eta_seconds"] = None if queue_position is None else queue_position * 60
        return payload


class JobStore:
    """按创建顺序保存任务；超出保留量时淘汰最老的已结束任务。"""

    def __init__(self, *, keep: int = 200) -> None:
        self._jobs: dict[str, Job] = {}
        self._order: list[str] = []
        self._keep = keep

    def add(self, job: Job) -> None:
        self._jobs[job.id] = job
        self._order.append(job.id)
        self._prune()

    def get(self, task_id: str) -> Job | None:
        return self._jobs.get(task_id)

    def list(self, *, limit: int = 10, status: str | None = None) -> list[Job]:
        jobs = [self._jobs[task_id] for task_id in reversed(self._order)]
        if status:
            jobs = [job for job in jobs if job.status == status]
        return jobs[: max(1, limit)]

    def pending_count(self) -> int:
        return sum(1 for job in self._jobs.values() if job.status in (STATUS_QUEUED, STATUS_RUNNING))

    def queue_position(self, job: Job) -> int | None:
        if job.status != STATUS_QUEUED:
            return None
        ahead = [
            other
            for other in self._jobs.values()
            if other.status in (STATUS_QUEUED, STATUS_RUNNING)
            and other.created_at <= job.created_at
            and other.id != job.id
        ]
        return len(ahead)

    def _prune(self) -> None:
        if len(self._order) <= self._keep:
            return
        removed = 0
        keep_ids: list[str] = []
        for task_id in self._order:
            job = self._jobs[task_id]
            if removed < len(self._order) - self._keep and job.status in TERMINAL:
                self._jobs.pop(task_id, None)
                removed += 1
                continue
            keep_ids.append(task_id)
        self._order = keep_ids
