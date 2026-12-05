"""Qwen-Image 生图能力的 MCP 服务端。

独立进程运行，只通过 HTTP 调用本机 ComfyUI，不依赖 ComfyUI 进程内状态，
因此可以给本机以外的 agent（内网远程）使用。

``build_server`` 延迟导入：MCP SDK 只装在服务自己的 venv 里，
ComfyUI 进程和单元测试都不应该因为缺这个依赖而失败。
"""

from __future__ import annotations

__all__ = ["build_server"]


def build_server():
    from .server import build_server as _build_server

    return _build_server()
