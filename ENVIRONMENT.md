# KoreAgent Next 环境说明

后端原生依赖见 `backend/pyproject.toml`，声明 Python 3.11+，项目 Conda 文件和 Dockerfile 使用 Python 3.12。FastAPI、Uvicorn、httpx、aiosqlite、Pydantic、python-dotenv、PyYAML 与 croniter 安装范围沿用原声明。桌面端使用 Node.js 20+、npm 和锁文件。

## Windows Host

```powershell
conda create -n koreagent-next python=3.12 -y
conda activate koreagent-next
python -m pip install -e ./backend
Copy-Item .env.example backend/.env
# 编辑 backend/.env 后执行
koreagent-next-host
```

Host 默认绑定 `127.0.0.1:8765`。健康入口 `GET /health`，交互入口 `WS /rpc`。原桌面安装/启动入口为 `scripts/setup-conda.ps1` 和 `scripts/start.ps1`，其中 Conda 搜索使用 PATH 或已激活环境中的 `CONDA_EXE`。

## Compose

```powershell
Copy-Item .env.example .env
# 编辑根 .env 后执行
docker compose up --build -d
```

容器将数据、工作区与 Skill 写入命名卷，Host 端口仅映射到本机。源码版默认在 `backend/.koreagent-next` 与 `backend/workspace` 生成运行数据。

| 变量 | 用途 |
| --- | --- |
| `KORENEXT_PROVIDER`、`KORENEXT_MODEL`、`KORENEXT_BASE_URL`、`KORENEXT_API_KEY` | 模型服务配置。密钥按服务申请并保留于本地。 |
| `KORENEXT_MEMORY_EMBEDDING_MODEL`、`KORENEXT_MEMORY_EMBEDDING_BASE_URL`、`KORENEXT_MEMORY_EMBEDDING_API_KEY` | 可选向量召回。配置后已审核记忆内容会交给所配置的嵌入服务。 |
| `KORENEXT_TAVILY_API_KEY` | 可选外部搜索。 |
| `KORENEXT_HOST`、`KORENEXT_PORT` | 本机运行的监听地址与端口。 |
| `KORENEXT_DATA_DIR`、`KORENEXT_WORKSPACE_DIR`、`KORENEXT_USER_SKILLS_DIR` | SQLite、可操作工作区与用户 Skill 等路径，可选覆盖。 |
| `KORENEXT_COMPUTER_ENABLED` | 默认关闭。电脑助手依赖支持的 macOS 运行环境与系统授权。 |

默认 SQLite 随 Host 初始化，无需预置数据库。模型与 Embedding 由所选服务提供，无项目内置权重。MCP 需配置各 Server 的命令、允许传递的环境变量和隔离要求。评测入口如需使用还依赖 Docker、外部基准数据和模型服务，具体配置以 `benchmark.py` 为准。本次未启动或执行评测。

