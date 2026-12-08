from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import __version__
from .application import Application, RpcFault
from .config import Settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("koreagent_next.server")
HEX_ID = re.compile(r"^[0-9a-f]{32}$")
LOOPBACK = {"127.0.0.1", "::1", "localhost", "testclient"}


#KoreAgent 里负责把后端 `run.event`、审批通知、流式事件推送给所有前端客户端的核心组件。
class Hub:
    """维护前端 WebSocket 连接，并广播 Run 状态与事件。"""
    #建立websocket连接，相当于长时间连接
    def __init__(self) -> None:
        self.clients: set[WebSocket] = set()
        self.lock = asyncio.Lock()

    async def add(self, ws: WebSocket) -> None:
        async with self.lock:
            self.clients.add(ws)

    async def remove(self, ws: WebSocket) -> None:
        async with self.lock:
            self.clients.discard(ws)

    async def broadcast(self, method: str, params: dict[str, Any]) -> None:
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        dead: list[WebSocket] = []
        async with self.lock:
            clients = list(self.clients)
        for client in clients:
            try:
                await client.send_json(payload)
            except Exception:
                dead.append(client)
        for client in dead:
            await self.remove(client)


#application：整个 Agent 业务内核（Run、审批、记忆、MCP、自动化、RPC 方法都在它里面）
def create_app(application: Application | None = None) -> FastAPI:
    """装配本地 HTTP、WebSocket 入口及 Application 生命周期。"""
    application = application or Application()
    hub = Hub()
    application.broadcast = hub.broadcast#内核获得推送前端的能力

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await application.start()
        logger.info("KoreAgent Next Host started")
        try:
            yield
            #这里 FastAPI 正式开始接收请求（HTTP、WebSocket 连接进来）
        finally:
            await application.close()

#FastAPI 推荐的**全局状态容器**，存跨请求共享对象
    app = FastAPI(title="KoreAgent Next Host", version=__version__, lifespan=lifespan)
    app.state.application, app.state.hub = application, hub

    if application.settings.web_dir:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

#这里使用http服务，不走websocket
    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "provider": application.settings.provider,
            "model": application.settings.model,
            "version": __version__,
        }

    def require_local(request: Request) -> None:
        if application.settings.web_dir:
            return  # Docker 端口仅绑定宿主机 loopback；容器内看到的是网关地址。
        host = request.client.host if request.client else ""
        if host not in LOOPBACK:
            raise HTTPException(403, "forbidden")

#运行产出物：生成的图片、导出表格、日志文件、仿真输出、截图等
    @app.get("/artifacts/{artifact_id}/content")
    async def artifact_content(artifact_id: str, request: Request) -> Response:
        require_local(request)
        #调用刚才的本地访问校验函数：非 Docker 模式下，**只允许本机 IP 请求，外部直接 403**
        if not HEX_ID.fullmatch(artifact_id):
            raise HTTPException(404, "not found")
        #交给业务内核 `Application`，根据 id 获取文件在磁盘上的真实路径
        path = await application.artifact_path(artifact_id)
        if not path:
            raise HTTPException(404, "not found")
        result = await application.artifact_get({"id": artifact_id})
        artifact = result["artifact"]
        #从存储（数据库）读取这条产物的元信息
        return FileResponse(
            path,
            media_type=artifact.get("mime_type") or "application/octet-stream",
            filename=artifact.get("filename") or "artifact",
            headers={"Cache-Control": "no-store"},
        )

#前端拿到 `observation_id` 后，请求这个地址获取桌面截图，渲染在界面上
    @app.get("/computer/screenshots/{observation_id}.png")
    async def computer_screenshot(observation_id: str, request: Request) -> Response:
        require_local(request)
        if not HEX_ID.fullmatch(observation_id):
            raise HTTPException(404, "not found")
        root = (application.settings.data_dir / "screenshots").resolve()
        path = (root / f"{observation_id}.png").resolve()
        try:
            path.relative_to(root)#如果攻击者传入类似 `../etc/passwd`，拼接后解析出来的路径不在 root 下，抛 `ValueError`，捕获后返回 404。
        except ValueError:
            raise HTTPException(404, "not found") from None
        if not path.is_file():
            raise HTTPException(404, "not found")
        return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-store"})

    async def handle(ws: WebSocket, payload: Any) -> None:
        request_id: str | int | None = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            await ws.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32600, "message": "Invalid Request"},
                }
            )
            return
        method, params = payload.get("method"), payload.get("params", {})
        if not isinstance(method, str) or not isinstance(params, dict):
            await ws.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32600, "message": "Invalid Request"},
                }
            )
            return
        fn = application.methods().get(method)
        if fn is None:
            if request_id is not None:
                await ws.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    }
                )
            return
        try:
            result = await fn(params)
            if request_id is not None:
                await ws.send_json({"jsonrpc": "2.0", "id": request_id, "result": result})
        except RpcFault as exc:
            if request_id is not None:
                error = {"code": exc.code, "message": exc.message}
                if exc.data is not None:
                    error["data"] = exc.data
                await ws.send_json({"jsonrpc": "2.0", "id": request_id, "error": error})
        except asyncio.CancelledError:
            if request_id is not None:
                await ws.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32001, "message": "Request cancelled"},
                    }
                )
        except Exception:
            logger.exception("RPC method %s failed", method)
            if request_id is not None:
                await ws.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32603, "message": "Internal error"},
                    }
                )

#正式建立ws长连接
    @app.websocket("/rpc")
    async def rpc(ws: WebSocket) -> None:
        if application.settings.web_dir and ws.headers.get("origin") not in application.settings.allowed_origins:
            await ws.close(code=1008)
            return
        await ws.accept()#完成 WebSocket 握手，正式建立长连接
        await hub.add(ws)#把这个 ws 对象加入 Hub 的客户端集合，从此这个连接可以收到后端 `broadcast` 推送的 run.event、截图通知
        tasks: set[asyncio.Task[Any]] = set()
        try:
            while True:#无限循环：持续阻塞等待前端发来文本消息，收到一条处理一条
                text = await ws.receive_text()
                try:
                    payload = json.loads(text)
                except json.JSONDecodeError:
                    await ws.send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32700, "message": "Parse error"},
                        }
                    )
                    continue
                task = asyncio.create_task(handle(ws, payload))
                tasks.add(task)#把任务放进集合，方便连接断开时统一取消；
                task.add_done_callback(tasks.discard)#任务正常跑完 / 异常结束后，自动从集合移除，防止 tasks 无限膨胀
        except WebSocketDisconnect:
            pass
        finally:
            await hub.remove(ws)
            for task in tasks:
                task.cancel()

    if application.settings.web_dir:
        app.mount("/", StaticFiles(directory=application.settings.web_dir, html=True), name="web")
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="KoreAgent Next local host")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()
    settings = Settings()
    uvicorn.run(
        create_app(Application(settings)),
        host=args.host or settings.host,
        port=args.port or settings.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
