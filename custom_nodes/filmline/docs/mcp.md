# Qwen-Image MCP 服务

把本机的 Qwen-Image-2.1 生图能力包装成标准 MCP 服务，给**其它机器上的 agent**
（opencode、Claude Desktop、豆包等）通过内网 HTTP 调用。

- 服务地址：`http://192.168.112.112:8900/mcp`（Streamable HTTP）
- 健康检查：`http://192.168.112.112:8900/health`
- 代码：`src/filmline/mcp/`，入口 `mcp_server.py`
- 生成逻辑直接复用 `filmline.generation`，与 Studio 面板是同一套工作流

## 为什么是独立进程

MCP 要跨机器用，就不能依赖 ComfyUI 进程内的 aiohttp 应用；服务只通过 HTTP
（`/prompt`、`/history`、`/view`、`/upload/image`）与本机 ComfyUI 通信。
它和 ComfyUI 是两个进程，ComfyUI 重启不会带走 MCP 的任务记录，反之亦然。

## 运行

```bash
cd /home/inspur/ComfyUI/custom_nodes/filmline

# 首次：独立 venv，不污染 ComfyUI 的依赖
/usr/bin/python3 -m venv .venv
.venv/bin/pip install -r mcp-requirements.txt

# 内网 HTTP（常驻由 systemd 负责，见下）
.venv/bin/python mcp_server.py --transport http --host 0.0.0.0 --port 8900

# 本机 stdio（给直接 spawn 子进程的客户端）
.venv/bin/python mcp_server.py --transport stdio
```

ComfyUI 必须先运行（本服务只提交工作流，不加载模型）。显存被别的推理服务
（如 Strata）占满时，任务会在 ComfyUI 侧失败并把错误回传给调用方。

### systemd

```bash
sudo cp deploy/qwen-image-mcp.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now qwen-image-mcp
journalctl -u qwen-image-mcp -f
```

## 工具

| 工具 | 作用 |
|---|---|
| `generate_image` | 文生图，参数 `prompt` / `size` / `resolution` / `count` / `seed`，立即返回 `task_id` |
| `edit_image` | 参考图编辑，额外接受 `images`（URL / data URI / 裸 base64，≤10 张） |
| `get_task` | 查任务状态；成功时给出图片 URL、像素尺寸、执行耗时 |
| `get_image` | 直接返回图片内容（MCP image content），供支持展示图片的客户端 |
| `list_tasks` | 最近任务列表，可按状态过滤 |
| `cancel_task` | 取消排队中/运行中的任务 |
| `capabilities` | 比例档位、模型、单卡显存、排队数等运行时信息 |

工作流固定参数对齐 Studio：Qwen-Image-2.1 GGUF（Q6_K）、30 步、cfg 1.0、euler/simple。
`size` 取 `16:9` / `9:16` / `1:1`，`resolution` 取 `1k` / `2k`（2K 为模型原生分辨率，明显更慢）。

## 异步语义

生成是长任务（1K 单张约 0.5–2 分钟，2K 更久），所以工具分两段：

```text
generate_image(...)   -> {"task_id": "img_xxx", "status": "queued", ...}
get_task("img_xxx")   -> running ... -> succeeded + images[].url
```

- 服务内部**串行执行**（单卡显存有限，并发只会互相 OOM），所以 `queued` 状态带
  `queue_position` 与粗略 `eta_seconds`。
- 任务记录在进程内存里（默认保留最近 200 条），**产物文件不删**；`images[].url`
  在服务重启后依然可以下载。
- 调用方建议 10–20 秒轮询一次。

## 参考图怎么传

同事的机器没有共享文件系统，因此参考图只接受三种形态：

```json
{"images": ["https://example.com/a.png"]}
{"images": ["data:image/png;base64,iVBORw0..."]}
{"images": ["iVBORw0..."]}
```

服务会校验格式（PNG / JPEG / WEBP / GIF / BMP）与大小（默认单张 25MB），
再用 `/upload/image` 放进 ComfyUI 的 input 目录，工作流用原生 `LoadImage` 读取，
不写 filmline 的资产库。第一张是主图，其余作为视觉参考。

## 客户端接入

### opencode（远程 MCP）

`~/.config/opencode/opencode.jsonc`：

```jsonc
{
  "mcp": {
    "qwen-image": {
      "type": "remote",
      "url": "http://192.168.112.112:8900/mcp",
      "enabled": true
    }
  }
}
```

### 只支持 stdio 的客户端（Claude Desktop、部分豆包版本）

用官方 `mcp-remote` 桥一层：

```json
{
  "mcpServers": {
    "qwen-image": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "http://192.168.112.112:8900/mcp"]
    }
  }
}
```

### 自检

```bash
curl -s http://192.168.112.112:8900/health
# {"ok":true,"service":"qwen-image-mcp",...,"comfyui":true}
```

## 环境变量

| 变量 | 默认值 | 作用 |
|---|---|---|
| `MCP_HOST` | `0.0.0.0` | 监听地址 |
| `MCP_PORT` | `8900` | 监听端口 |
| `MCP_PUBLIC_BASE_URL` | `http://<内网 IP>:8900` | 拼图片 URL；机器有多网卡/代理时显式指定 |
| `MCP_DATA_DIR` | `<filmline 数据目录>/mcp` | 任务产物根目录 |
| `MCP_MAX_QUEUE` | `8` | 最大排队数，满了直接拒绝 |
| `MCP_IMAGE_TIMEOUT` | `900` | 单个任务超时秒数 |
| `MCP_MAX_REF_BYTES` | `26214400` | 单张参考图大小上限 |
| `MCP_KEEP_TASKS` | `200` | 内存中保留的任务条数 |
| `MCP_AUTH_TOKEN` | 空（不鉴权） | 设置后要求 `Authorization: Bearer <token>` |
| `FILMLINE_COMFY_URL` | `http://127.0.0.1:8188` | ComfyUI 地址 |

`lan_ip()` 会跳过 Docker 网桥与 Clash TUN（198.18.0.0/15），优先选 192.168/10/172 物理网卡；
自动探测不对时用 `MCP_PUBLIC_BASE_URL` 覆盖。

## 安全

当前内网**不鉴权**（按部署约定），意味着同网段任何人都能提交生成任务、占满显卡。
需要收紧时设置 `MCP_AUTH_TOKEN`，`/health` 保持免鉴权以便探活。

## 排错

| 现象 | 原因 |
|---|---|
| `comfyui: false` | ComfyUI 没起，或 `FILMLINE_COMFY_URL` 不对 |
| 任务 `failed` + 显存相关报错 | 显卡被其它推理服务占用（Strata / yolo 等） |
| 图片 URL 打不开但 `get_image` 正常 | `MCP_PUBLIC_BASE_URL` 指向了代理/TUN 地址 |
| 客户端连不上但 `/health` 正常 | 客户端只支持 stdio，用 `mcp-remote` 桥接 |
