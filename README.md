# mineru-wsl-mcp

在 **Windows + WSL2（NVIDIA GPU）** 上本地离线部署 **MinerU 4.5**，并将其封装为 **按需冷启动、平时 0 显存占用、支持异步 Submit + Poll** 的 `stdio` MCP Server，供 Antigravity、OpenIDEA、IntelliJ IDEA、Cursor、Claude Desktop 等客户端复用。

---

## 为什么做这个封装

- **完全离线、零云端额度限制**：直接调用本地 GPU 上的 `mineru-kit`，无需上传敏感文档到第三方 API。
- **平时 0 显存占用**：不常驻 `vLLM` 进程，解析完立即释放显存（适合游戏/开发共用显卡的单机环境）。
- **绕开 MCP 客户端 3 分钟硬超时**：同步 `parse_document` 只负责快档位（`flash` / `basic`）；重的 `standard` / `advanced`（`vLLM` 冷启动）走异步 `submit_parse_job` + `get_parse_job` 轮询，带幂等去重、进度日志与取消释放显存。
- **自动转换 Windows 路径**：客户端直接传 `D:\docs\paper.pdf` 或 `\\wsl.localhost\Ubuntu\...`，自动转为 WSL 路径。
- **严防 `stdio` 通道污染**：所有子进程输出全部捕获隔离，确保 `stdout` 仅输出纯净 JSON-RPC。
- **零 C 盘占用**：虚拟环境、依赖缓存与模型权重全部留在 WSL2 虚拟磁盘内（请先把 WSL2 放到非 C 盘）。

---

## 实测性能参考（单页 PDF 冷启动）

测试环境：WSL2 Ubuntu 26.04 / Python 3.11 / `mineru[full] 4.5.6` / PyTorch `2.14.0+cu130` / vLLM `0.35.0` / NVIDIA GeForce RTX 5060 Ti 16GB（Blackwell `sm_120`）。

| 档位 | 是否启动 `vLLM` | 1 页测试 PDF 总耗时 | 特点与适用场景 |
| :--- | :--- | :--- | :--- |
| **`flash`** | 否（0 显存） | **`1.88 s`**（推理 `0.76 s`） | 原生 Office（PPT/Word/Excel）与带文本层电子版 PDF 秒出 |
| **`basic`**（`ocr_mode="ocr"`） | 否（仅 PyTorch 小模型） | **`95.69 s`** | 走 CUDA 小模型，安全低于 MCP 3 分钟硬超时 |
| **`standard`**（`ocr_mode="ocr"`） | 是 | **`~176 s`**（`vLLM` 启动占 `137 s`） | 公式转 LaTeX 质量最高，**必须走异步任务**（否则易撞 3m 超时） |

> 提示：批量解析多个 PDF 时，直接传**目录路径**给 `submit_parse_job`，整个目录只会冷启动一次 `vLLM`。

---

## 完整复现步骤（新电脑照着做）

### 1. 先确认 WSL2 磁盘位置（别塞爆 C 盘）

在 Windows PowerShell 查看各盘空间和 WSL2 `ext4.vhdx` 实际位置：

```powershell
Get-PSDrive -PSProvider FileSystem | Select-Object Name,@{N='UsedGB';E={[math]::Round($_.Used/1GB,2)}},@{N='FreeGB';E={[math]::Round($_.Free/1GB,2)}}
Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss\*' | Format-List DistributionName,BasePath
```

完整安装 `mineru[full]` + 模型大约需要 **12 GB**（`venv` ~9 GB + `standard` 模型 ~2.6 GB）。如果 WSL2 在 C 盘且空间紧张，请先迁移到数据盘。

### 2. 在 WSL2 中创建环境并安装 `mineru[full]`

> 务必使用 **阿里云 PyPI 镜像**，国内网络直连默认 PyPI 极易卡住。

```bash
# 如未安装 uv
curl -LsSf https://astral.sh/uv/install.sh | sh

# 创建独立虚拟环境（Python 3.11+）
~/.local/bin/uv venv ~/mineru_env --python 3.11

# 安装 MinerU 完整版（含 torch + vllm；同时也自带 mcp 2.x）
~/.local/bin/uv pip install --python ~/mineru_env/bin/python \
  -i https://mirrors.aliyun.com/pypi/simple \
  -U 'mineru[full]>=4.0,<5'
```

### 3. 验证 GPU 与 `vLLM` 检测

```bash
~/mineru_env/bin/python -c "import torch, vllm; print(torch.__version__, torch.cuda.is_available(), torch.cuda.get_device_name(0), torch.cuda.get_device_capability(0), vllm.__version__)"
~/mineru_env/bin/mineru-kit hardware info --json
```

预期输出关键字段：
- `torch`: `2.14.0+cu130`、`cuda: true`（RTX 50 系列 Blackwell 算力 `(12, 0)` 正常识别）
- `vllm`: `0.35.0`、`status: "ok"`
- `selection`: `"small_backend": "torch"`, `"vlm_engine": "vllm"`

### 4. 从 ModelScope 下载 `standard` 档位模型并校验

```bash
~/mineru_env/bin/mineru-kit models download \
  --tier standard \
  --small-backend torch \
  --vlm-engine vllm \
  --source modelscope

~/mineru_env/bin/mineru-kit models verify \
  --tier standard \
  --small-backend torch \
  --vlm-engine vllm
```

模型默认下载至 `~/.mineru/models`（位于 WSL2 虚拟盘内），校验应输出：
- `MinerU-4.5_models_torch: ok`
- `MinerU2.5-Pro-2605-1.2B: ok`

### 5. 部署本仓库 `server.py`

```bash
mkdir -p ~/mineru_mcp
cp server.py ~/mineru_mcp/server.py
chmod +x ~/mineru_mcp/server.py
~/mineru_env/bin/python -m py_compile ~/mineru_mcp/server.py
```

可选环境变量（不设则自动探测）：
- `MINERU_KIT`：`mineru-kit` 可执行文件路径（默认自动查找同目录 venv、`~/mineru_env/bin/mineru-kit` 或 `PATH`）
- `MINERU_MODELS_DIR`：模型目录（默认 `~/.mineru/models`）
- `MINERU_OUTPUT_DIR`：默认输出与 `.jobs` 任务目录（默认 `~/mineru_outputs`）
- `MINERU_JOB_TTL_SECONDS`：异步任务元数据保留时间（默认 `86400` 秒 / 24 小时）

---

## MCP 工具一览

| 工具 | 类型 | 用途 |
| :--- | :--- | :--- |
| `mineru_status` | 同步（毫秒级） | 检查 `mineru-kit` 版本与已下载模型（已过滤 `.downloads` / `.locks` 隐藏目录），**0 显存** |
| `parse_document` | 同步（默认超时 `160s`） | 默认 `tier="auto"`（原生 Office/文本走 `flash`，PDF/图片走 `basic`），短文本内联返回，超长/`zip`/目录自动落盘 |
| `submit_parse_job` | 异步提交（秒返） | 适合 `standard` / `advanced`、大 PDF 或整目录；立即返回 `job_id`，**带幂等去重**（相同活跃任务直接复用） |
| `get_parse_job` | 异步轮询 | 返回 `running` / `completed` / `failed` / `cancelled` 状态、实时 `progress_tail` 日志、耗时及结果内容 |
| `cancel_parse_job` | 取消任务 | 向任务进程组发送 `SIGTERM`，立即停止推理并释放显存 |

---

## 客户端配置示例

将 `<WSL_USER>` 替换为你的 WSL 用户名（如 `whoami` 的输出），详见 [mcp_config.example.json](./mcp_config.example.json)。

### Antigravity
写入全局配置 `~/.gemini/config/mcp_config.json`（Windows 为 `%USERPROFILE%\.gemini\config\mcp_config.json`）：

```json
{
  "mcpServers": {
    "mineru-local": {
      "command": "wsl",
      "args": [
        "-d",
        "Ubuntu",
        "--",
        "/home/<WSL_USER>/mineru_env/bin/python",
        "/home/<WSL_USER>/mineru_mcp/server.py"
      ]
    }
  }
}
```

> **UI 小提醒**：Antigravity 桌面端的「设置 → 通用 → MCP 工具」页可能不会立刻显示通过 `mcp_config.json` 写入的 `stdio` 服务，但底层 Agent 已经挂载生效（或重开桌面端后在「插件 / 自定义 → 已安装 → MCP 服务器」查看）。

### OpenIDEA
不要配到 `智能体 > MCP > IDE 服务器`（那是把 OpenIDEA 自己暴露给外部 Agent）。

正确路径：**`智能体 > MCP > 外部服务器`** → 右上角选 **`全局`** → **`添加服务器...`**（或 **`⋮`** 从 JSON 导入），填入上面同一组 `command` 与 `args`。

### IntelliJ IDEA（JetBrains AI Assistant）
`File > Settings > Tools > AI Assistant > Model Context Protocol (MCP)` → **`+`** → **As JSON**，粘贴同一份 JSON，选择 Global 或 Project 后勾选启用。

---

## Windows 端到端自检脚本

仓库内置了无硬编码路径的 PowerShell `stdio` 测试脚本，从 Windows 真实拉起 WSL MCP 进程并验证纯净 JSON-RPC、工具发现、状态查询与异步 `flash` 解析：

```powershell
.\tests\smoke_test_stdio.ps1 -WslUser "<WSL_USER>" -TestPdfPath "D:\path\to\sample.pdf"
```

---

## 踩坑清单（重点必看）

以下是本次从零部署到实际接入 Antigravity / OpenIDEA 时真实踩到的全部坑与解法：

### 坑 1：WSL2 下装基础版 `mineru` 跑不起 GPU（`onnx` / `llama-cpp` 双坑）
- **现象**：按官方快速开始装基础版 `mineru>=4.0,<5` 后，跑 `mineru-kit hardware info --json` 会看到：
  - `onnx`: 只有 `CPUExecutionProvider`（WebGPU 在 WSL2 `dxgkrnl` 下因 `webgpu_architecture_policy` 被强制回退到 CPU）；
  - `llama-cpp`: 报错 `RuntimeError: Cannot find the packaged ggml device registry library`（自带库只有 CPU / Vulkan，而 WSL2 没有暴露 Vulkan GPU 设备）。
- **解法**：在 WSL2 + NVIDIA GPU 环境下**直接装 `mineru[full]`**，强制切到 `torch`（CUDA）+ `vllm`。实测 `mineru[full] 4.5.6` 会安装 `torch 2.14.0+cu130` 与 `vllm 0.35.0`，开箱支持 RTX 5060 Ti（Blackwell `sm_120`）。

### 坑 2：`mineru[full]` 自带 `mcp 2.x`，`FastMCP` 已改名为 `MCPServer`
- **现象**：老教程几乎都写 `from mcp.server.fastmcp import FastMCP`，在 `mineru_env` 里运行直接报：
  `ModuleNotFoundError: No module named 'mcp.server.fastmcp'`
- **原因**：`mineru[full]` 拉入的 **`mcp` 版本是 `2.4.1`**。
- **解法**：改用 **`from mcp.server.mcpserver import MCPServer`**，并通过 `mcp.run(transport="stdio")` 启动（本仓库 `server.py` 已适配）。

### 坑 3：同步跑 `tier="standard"` 必然撞上 MCP 3 分钟硬超时
- **现象**：调用 `parse_document(..., tier="standard")` 时客户端报错：
  `MCP tool call to server "mineru-local" timed out after 3m0s: context deadline exceeded`
- **根因**：Antigravity 对单次 MCP 工具调用有 **`3m0s`（180s）硬超时**。而单页 PDF 冷启动 `vllm-async-engine`（加载权重 + 编译 + CUDA Graph warmup）就要耗时 **`137.12s`**，加上版面预测与收尾总计约 **`176s`**——只要文件稍大一点就会超时。
- **解法**：采用社区主流的 **「分层默认路由 + 异步 Submit/Poll」**：
  - 同步 `parse_document` 默认 `tier="auto"`（Office/文本走 `flash` ~2s，PDF/图片走 `basic` ~95s），且默认 `timeout_seconds=160`（主动低于客户端 180s 截止时间，返回明确提示而不是被外部硬杀）；
  - 重型 `standard` / `advanced`、扫描大文档、目录批处理一律走 `submit_parse_job` + `get_parse_job`。

### 坑 4：`mineru-kit` 默认 PyPI 与模型源在国内极慢甚至卡死
- **现象**：`uv pip install 'mineru>=4.0,<5'` 不指定镜像时超过 3 分钟无任何输出。
- **解法**：
  - PyPI 加 `-i https://mirrors.aliyun.com/pypi/simple`（实测基础版 13 秒装完，`[full]` 约 4.5 分钟）；
  - 模型下载加 `--source modelscope`（实测 ~20–25 MB/s，2 分钟左右下完 `standard` 全套模型）。

### 坑 5：PowerShell 调 `wsl -- bash -c` 的双引号与 `$VAR` 展开陷阱
- **现象**：在 PowerShell 里写 `wsl -d Ubuntu -- bash -c "export PATH=$HOME/.local/bin:$PATH; ..."` 时，`$HOME` 和内层双引号会被 PowerShell 提前展开或吞掉，导致 bash 报错。
- **解法**：尽量不套多层引号；`mcp_config.json` 中直接用 JSON `args` 数组调用 `wsl -d Ubuntu -- <绝对路径python> <绝对路径server.py>`，彻底绕开 shell 解释。

### 坑 6：WSL 的 `localhost` 代理警告是否会破坏 `stdio` MCP？
- **现象**：每次启动 `wsl` 都会打印 `wsl: 检测到 localhost 代理配置，但未镜像到 WSL`。
- **实测结论**：该提示严格输出在 **`stderr`**，不会污染 **`stdout`** 的 JSON-RPC 通道；但 **`server.py` 必须用 `subprocess.run(..., capture_output=True)` 或文件重定向隔离 `mineru-kit` 的进度条/日志**，否则进度条会冲毁 MCP 通信。

### 坑 7：PowerShell 测试 `stdio` MCP 时，写完 `stdin` 就关闭会丢响应
- **现象**：向 `stdin` 一次性写入 `initialize`、`tools/list`、`tools/call` 并立即 EOF，只能收到前两条响应。
- **原因**：`stdio` MCP Server 检测到 `stdin` 关闭后会立刻退出，未完成的异步 `tools/call` 来不及返回。
- **解法**：测试脚本应使用**无 BOM 的 UTF-8** 并保持 `stdin` 开启，逐条 `ReadLine()` 等到工具返回后再关闭（见 `tests/smoke_test_stdio.ps1`）。

### 坑 8：OpenIDEA 配错成 `IDE 服务器`、Antigravity UI 没显示已加载服务
- **OpenIDEA**：`智能体 > MCP > IDE 服务器` 是对外暴露 IDE 自身；接入本服务要去 **`智能体 > MCP > 外部服务器`**。
- **Antigravity 桌面端**：通过 `mcp_config.json` 配置的 `stdio` 服务可能不在「设置 → 通用 → MCP 工具」中实时刷新，但实际已被 Agent 加载；重开客户端或直接测试调用 `mineru_status` 即可确认。

### 坑 9：`~/.mineru/models` 下存在 `.downloads`、`.locks` 隐藏目录
- **现象**：直接列出 `MODELS_DIR.iterdir()` 会把 `.downloads`、`.locks` 当成模型名返回。
- **解法**：过滤 `not p.name.startswith(".")`（本仓库已修复）。

---

## 与官方 `mineru-open-mcp` 的区别

- **官方 `mineru-open-mcp`**：默认走 MinerU 云端 API（免 Key Flash 模式有页数/大小限制），适合不想本地部署 GPU 的场景。
- **本仓库 `mineru-wsl-mcp`**：100% 走本地 WSL2 GPU，离线无隐私泄露、无页数限制、平时 0 显存占用，且内置异步 Submit/Poll 解决重型冷启动超时。

---

## License

MIT
