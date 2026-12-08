# Self-Evolution AI Agent Harness

## 1. 项目简介

Self-Evolution AI Agent Harness 是一个本地 Agent Host。它负责把模型调用、工具执行、用户审批、进度事件和持久化组合成可观察的 Run。核心目标是让需要多个工具步骤的任务可以限额执行、审阅副作用，并在中断后继续处理。Host 可独立使用，也提供 React/Electron 客户端。

## 2. 系统架构

```mermaid
flowchart TD
    UI["桌面客户端或 CLI"] --> Host["FastAPI / WebSocket JSON-RPC"]
    Host --> Run["异步 Run 与 Step"]
    Run --> Context["上下文预算与知识检索"]
    Context --> LLM["模型服务"]
    LLM --> Run
    Run --> Policy["参数校验与权限审批"]
    Policy --> Tools["内置工具与 MCP"]
    Tools --> Run
    Run --> SQL["SQLite 事件、Run、Checkpoint"]
    Context --> Knowledge["记忆 Markdown / SQLite 索引 / Wiki"]
```

## 3. Run 与 Step

`application.py` 接收会话请求后建立 Run，以 asyncio Task 执行。每个 Step 组装消息与已激活工具，检查用量和上下文窗口，调用模型并记录事件。模型有工具请求时按当前模式、参数、预算和审批状态处理，将返回结果加入后续上下文。Plan 模式使用受限能力创建计划草稿，普通模式开放配置允许的业务工具。审批是运行状态的一部分。

`context.py` 估算消息与工具声明占用，为输出保留窗口空间，对长工具结果裁剪、摘要并按轮移除历史。`runtime_policy.py` 管理模型调用次数与 Token 用量的预警、收尾和硬限制。每步输入窗口预算与整次 Run 累计预算分别控制。

## 4. Checkpoint 与恢复

每次模型调用前保存当前消息、累计用量、当前 Step、计划任务编号、激活工具和模型调用计数。工具完成后再次保存，并将下一步指针推进。恢复入口读取旧 Run 的最新可用记录，克隆到新 Run 后从保存的 Step 继续。外部副作用与 SQLite 检查点是不同事务，重新执行涉及副作用的动作时仍需结合工具语义判断。

## 5. 记忆、Wiki 与 Skill

| 能力 | 持久化与执行方式 |
| --- | --- |
| 长期记忆 | Markdown 内容与 SQLite 检索索引。每个 Run 召回已审核摘要，模型按需读取正文。 |
| 核心记忆 | `memory/CORE.md` 保存长期工作偏好与稳定约束，作为运行上下文的一部分。 |
| 项目 Wiki | SQLite 持久化带文件或历史 Run 来源的项目记录。已审核索引进入上下文，详情用工具读取。 |
| Embedding 与排序 | 默认 FTS5。配置嵌入服务后融合文本与向量召回，使用 RRF；向量服务失败时回退文本检索。 |
| Skill Learning | 重复成功的 Run 可产生待审核候选。候选需经审核才进入可用 Skill；安装和更新保留版本记录。 |

## 6. MCP、参数与写权限

`mcp.py` 管理已配置的 MCP 子进程、工具注册与命名空间，并向模型声明服务端提供的 `inputSchema`。Host 解析工具参数，按操作检查必填参数、路径或 URL 等边界，然后按权限要求分发。`permissions.py` 管理带作用域的权限规则，`application.py` 编排同意、拒绝、一次性批准和审批等待。支持平台上使用 macOS Seatbelt 约束需隔离的子进程，在欠缺相应隔离能力的平台默认拒绝需要该能力的入口。

## 7. 并发与观测

FastAPI/WebSocket 接入通过 asyncio Task 调度 Run。应用持有在途 Run、审批和订阅状态，通过 SQLite 保存会话、消息、Run、事件、审批、Checkpoint、证据、Wiki 和 Skill 版本。使用方式为本地单 Host，桌面自动化有独占租约。Trace 支持查阅模型请求、已声明工具、调用结果、事件和用量。

## 8. 技术栈与目录

| 路径 | 用途 |
| --- | --- |
| `backend/kore_next/` | Host、Run/Step、模型客户端、工具、权限、SQLite 和知识层 |
| `desktop/src/`、`desktop/electron/` | 客户端、流式事件、审批与 Run 视图 |
| `backend/pyproject.toml`、`desktop/package-lock.json` | 后端依赖、控制台入口与前端锁定依赖 |
| `evaluation/run_mini_benchmark.py`、`backend/kore_next/benchmark*.py` | 评测入口与容器执行框架 |

Python 3.12、FastAPI、Asyncio、aiosqlite、SQLite FTS5、WebSocket JSON-RPC、httpx、React、TypeScript、Electron 和 Vite。

## 9. 环境、安装与启动

后端可单独启动，桌面端和 Docker 带各自配置入口。模型服务可按适配器配置，Embedding、搜索与 MCP 按需提供。见 [ENVIRONMENT.md](ENVIRONMENT.md)。

```shell
python -m pip install -e ./backend
koreagent-next-host
```

## 10. 当前实现边界与后续优化

Windows 可以使用 Host 和桌面客户端。macOS Computer Helper 和 Seatbelt 依赖相应系统能力。评测框架随代码保留，用户数据、模型密钥、历史评测记录及运行产物已清理。此轮未运行项目。后续可加强跨进程 Run 协调、外部副作用去重及回放证据的保留策略。

