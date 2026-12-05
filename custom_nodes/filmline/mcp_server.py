#!/usr/bin/env python3
"""Qwen-Image MCP 服务入口。

用法::

    # 内网 HTTP 服务（给同事电脑上的 agent 用）
    python mcp_server.py --transport http --host 0.0.0.0 --port 8900

    # 本机 stdio（给直接 spawn 子进程的客户端用）
    python mcp_server.py --transport stdio

单卡显存有限，服务内部串行执行生成任务；调用方拿到 task_id 后轮询。
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from filmline.mcp import build_server  # noqa: E402
from filmline.mcp import config as mcp_config  # noqa: E402

_LOG = logging.getLogger("filmline.mcp")


class BearerAuth:
    """可选的 ASGI 鉴权：Authorization: Bearer <token> 或 ?token=<token>。

    ``MCP_AUTH_TOKEN`` 为空时完全不启用，保持内网免鉴权的默认行为。
    """

    def __init__(self, app, token: str) -> None:
        self._app = app
        self._token = token
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get("path") == "/health":
            await self._app(scope, receive, send)
            return

        authorized = any(
            name == b"authorization" and value.strip() == self._expected
            for name, value in scope.get("headers") or []
        )
        if not authorized:
            query = scope.get("query_string") or b""
            params = dict(
                item.split(b"=", 1) for item in query.split(b"&") if b"=" in item
            )
            authorized = params.get(b"token") == self._token.encode()

        if not authorized:
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": b'{"ok": false, "error": "unauthorized"}',
                }
            )
            return
        await self._app(scope, receive, send)


def main() -> None:
    parser = argparse.ArgumentParser(description="Qwen-Image MCP 服务")
    parser.add_argument(
        "--transport",
        choices=("http", "stdio"),
        default=os.environ.get("MCP_TRANSPORT", "http"),
        help="http：内网远程调用（默认）；stdio：本机子进程",
    )
    parser.add_argument("--host", default=None, help="监听地址，默认 MCP_HOST 或 0.0.0.0")
    parser.add_argument("--port", type=int, default=None, help="监听端口，默认 MCP_PORT 或 8900")
    parser.add_argument("--verbose", action="store_true", help="输出 DEBUG 日志")
    args = parser.parse_args()

    if args.host:
        os.environ["MCP_HOST"] = args.host
    if args.port:
        os.environ["MCP_PORT"] = str(args.port)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    server = build_server()
    if args.transport == "stdio":
        _LOG.info("MCP 以 stdio 启动（本机客户端）")
        server.run("stdio")
        return

    import uvicorn

    app = server.streamable_http_app()
    token = mcp_config.auth_token()
    if token:
        app = BearerAuth(app, token)
        _LOG.info("已启用 Bearer Token 鉴权")
    else:
        _LOG.warning("未设置 MCP_AUTH_TOKEN，内网内任何客户端都可调用")

    host = mcp_config.host()
    port = mcp_config.port()
    _LOG.info("MCP 监听 http://%s:%s/mcp（产物 %s）", host, port, mcp_config.public_base_url())
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="debug" if args.verbose else "info",
        access_log=False,
    )


if __name__ == "__main__":
    main()
