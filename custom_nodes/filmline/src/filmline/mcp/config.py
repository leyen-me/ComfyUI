"""MCP 服务配置：全部走环境变量，便于 systemd / 容器覆盖。

默认值对齐本机部署（ComfyUI 在 8188，服务经 8900 暴露给内网）。
"""

from __future__ import annotations

import os
import socket
from functools import lru_cache
from pathlib import Path

DEFAULT_COMFY_URL = "http://127.0.0.1:8188"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8900


def comfy_url() -> str:
    return os.environ.get("FILMLINE_COMFY_URL", DEFAULT_COMFY_URL).rstrip("/")


def host() -> str:
    return os.environ.get("MCP_HOST", DEFAULT_HOST)


def port() -> int:
    return int(os.environ.get("MCP_PORT", DEFAULT_PORT))


_VIRTUAL_IFACE_PREFIXES = ("lo", "br-", "docker", "veth", "virbr", "tun", "tap", "Meta")


def _interface_ipv4(name: str) -> str | None:
    """用 SIOCGIFADDR 取网卡 IPv4，避免依赖 iproute2 输出格式。"""
    import fcntl
    import struct

    request = struct.pack("256s", name.encode()[:15])
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            return socket.inet_ntoa(fcntl.ioctl(probe.fileno(), 0x8915, request)[20:24])
        except OSError:
            return None


@lru_cache(maxsize=1)
def lan_ip() -> str:
    """探测本机内网地址，用于拼出同事可直接访问的图片 URL。

    这台机器同时跑 Docker 网桥和 Clash TUN（198.18.0.0/15），默认路由不一定是
    真实内网口，因此按网卡名与网段挑一张物理内网地址。
    """
    candidates: list[tuple[str, str]] = []
    for _, name in socket.if_nameindex():
        if name.startswith(_VIRTUAL_IFACE_PREFIXES):
            continue
        address = _interface_ipv4(name)
        if not address or address.startswith(("127.", "169.254.", "198.18.", "198.19.")):
            continue
        candidates.append((name, address))

    for prefix in ("192.168.", "10.", "172."):
        for _, address in candidates:
            if address.startswith(prefix):
                return address
    return candidates[0][1] if candidates else socket.gethostname()


def public_base_url() -> str:
    """对外可见的服务地址；远程 agent 用它下载图片。"""
    override = os.environ.get("MCP_PUBLIC_BASE_URL", "").strip()
    if override:
        return override.rstrip("/")
    served_host = os.environ.get("MCP_HOST", DEFAULT_HOST)
    if served_host in ("0.0.0.0", "::", ""):
        served_host = lan_ip()
    return f"http://{served_host}:{port()}"


def data_dir() -> Path:
    """任务产物与临时文件根目录，默认跟 filmline 数据放在一起。"""
    override = os.environ.get("MCP_DATA_DIR", "").strip()
    if override:
        path = Path(override).expanduser()
    else:
        from .. import config as filmline_config

        path = filmline_config.data_dir() / "mcp"
    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def work_dir() -> Path:
    path = data_dir() / "tasks"
    path.mkdir(parents=True, exist_ok=True)
    return path


def max_queue() -> int:
    return max(1, int(os.environ.get("MCP_MAX_QUEUE", "8")))


def image_timeout() -> float:
    return float(os.environ.get("MCP_IMAGE_TIMEOUT", "900"))


def max_ref_images() -> int:
    from .. import generation

    return generation.MAX_IMAGE_REFS


def max_ref_bytes() -> int:
    return int(os.environ.get("MCP_MAX_REF_BYTES", str(25 * 1024 * 1024)))


def keep_tasks() -> int:
    """内存里保留多少个已结束任务（产物文件不删）。"""
    return max(10, int(os.environ.get("MCP_KEEP_TASKS", "200")))


def auth_token() -> str:
    """可选 Bearer Token；为空表示内网不鉴权。"""
    return os.environ.get("MCP_AUTH_TOKEN", "").strip()
