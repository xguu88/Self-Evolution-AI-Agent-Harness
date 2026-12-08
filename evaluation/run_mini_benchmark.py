"""Offline fixture driver for the real KoreAgent Harness."""
import asyncio
import faulthandler
import hashlib
import importlib.util
import json
import sqlite3
import sys
import threading
import time
import tomllib
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx

from kore_next import __version__
from kore_next.agent import CORE_TOOLS, ModelClient, ModelReply, builtin_tool_definitions
from kore_next.application import Application
from kore_next.config import Settings
from kore_next.context import context_window
from kore_next.sandbox import SandboxError, SandboxSupervisor


ROOT = Path(__file__).resolve().parents[1]
START = datetime.now().astimezone()
OUT = ROOT / "evaluation" / ("run-" + START.strftime("%Y%m%d-%H%M%S-%f"))
FILES = ("README.md", "backend/pyproject.toml", "desktop/package.json")
DETAIL = ("backend/kore_next/checkpoint.py", "desktop/electron/main.ts")
SEED = "项目代号：KORE-TEST-2026。技术栈：Python 3.12、FastAPI、Electron、SQLite。约束：不使用 Docker；不修改原始配置；所有任务必须支持失败恢复。"
MISSING = "KORE_TEST_NONEXISTENT_2026.txt"
MODULE = "kore_fixture_missing_decoder_2026"


class InProcessSelector:
    def __init__(self):
        self.wakeup = threading.Event()

    def select(self, timeout=None):
        self.wakeup.wait(timeout)
        self.wakeup.clear()
        return []

    def close(self):
        self.wakeup.set()


class InProcessLoop(asyncio.SelectorEventLoop):
    """Use a thread event for local coroutine wakeups, with no network socket."""
    def __init__(self):
        super().__init__(InProcessSelector())

    def _make_self_pipe(self):
        pass

    def _close_self_pipe(self):
        pass

    def _write_to_self(self):
        self._selector.wakeup.set()


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def dump(name, value):
    (OUT / name).write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def active_config(settings):
    with sqlite3.connect(settings.database.as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        def kv(key, fallback):
            row = db.execute("SELECT value_json FROM kv WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else fallback

        saved = kv("model_settings", {})
        provider = saved.get("default_provider", settings.provider)
        item = next((p for p in saved.get("providers", []) if p.get("provider") == provider), {})
        model = item.get("model") or settings.model
        url = urlsplit(item.get("base_url") or settings.base_url)
        endpoint = f"{url.scheme}://{url.hostname}{':' + str(url.port) if url.port else ''}{url.path}"
        archived = db.execute("SELECT data_json FROM events WHERE type='assistant_message'").fetchall()
        history = [
            {k: e.get(k) for k in ("run_id", "provider", "model", "event_time")}
            for (raw,) in archived for e in [json.loads(raw)]
            if e.get("provider") == provider and e.get("model") == model
            and (e.get("usage") or {}).get("total_tokens", 0) > 0
        ]
        skills = kv("skills", [])
        mcp = kv("mcp", {"servers": []})["servers"]
    folders = (settings.data_dir / "skills" / "project", settings.user_skills_dir)
    discovered = sum(
        1 for base in folders if base.is_dir() for folder in base.iterdir()
        if folder.is_dir() and not folder.is_symlink() and (folder / "SKILL.md").is_file()
    )
    return dict(
        provider=provider, model=model, endpoint=endpoint, model_version=None, historical_observations=history,
        configured_mcp=len(mcp), enabled_mcp=sum(bool(x.get("enabled", True)) for x in mcp),
        persisted_skills=len(skills), discovered_skill_dirs=discovered, original_session=None,
        workspace=str(ROOT), configured_workspace=str(settings.workspace_dir),
        python=sys.version.split()[0], agent_version=__version__, platform=sys.platform,
        context_limit_harness=context_window(provider, model), max_steps=settings.max_steps,
        token_thresholds=[settings.run_warning_tokens, settings.run_finalization_tokens, settings.run_hard_tokens],
        call_thresholds=[settings.run_warning_model_calls, settings.run_finalization_model_calls, settings.run_hard_model_calls],
        network_model_requests=0, started_at=START.isoformat(),
        builtin_tools=sorted(d["function"]["name"] for d in builtin_tool_definitions("normal")),
        initial_tools=sorted(CORE_TOOLS),
    )


def read(path):
    return ("read_file", {"path": path})


def reply(tag, calls=(), content=None):
    return ModelReply(content, None, [
        {"id": f"{tag}-{i}", "name": name, "arguments": args}
        for i, (name, args) in enumerate(calls, 1)
    ], {})


async def main():
    OUT.mkdir(parents=True, exist_ok=False)
    settings = Settings()
    env = active_config(settings)
    dump("environment.json", env)
    protected = [ROOT / p for p in (*FILES, *DETAIL, "backend/kore_next/application.py",
                                    "backend/kore_next/agent.py", "desktop/package-lock.json")]
    protected += [settings.database]
    protected += [p for p in (ROOT / "backend" / ".env", settings.data_dir / "settings" / "secrets.json") if p.is_file()]
    before = {str(p): sha(p) for p in protected}
    scoped = replace(settings, data_dir=OUT / "instance", workspace_dir=ROOT,
                     user_skills_dir=OUT / "user-skills", computer_enabled=False,
                     benchmark_container=False, api_key="", memory_embedding_model="",
                     memory_embedding_api_key="", memory_embedding_base_url="", web_dir=None)
    app = Application(scoped)
    await app.start()
    await app.db.set_json("model_settings", {
        "default_provider": env["provider"],
        "providers": [{"provider": env["provider"], "model": env["model"], "base_url": env["endpoint"]}],
        **{role: {"enabled": False} for role in ("reflection", "maintenance", "summary", "skill_learning")},
    })
    cid = (await app.conversation_create({}))["conversation"]["id"]
    task = await app.task_service.create(
        title="KoreAgent 项目技术分析", goal="三阶段分析并保存隔离报告", conversation_id=cid,
        steps=[{"id": str(i), "title": name} for i, name in enumerate(
            ("技术栈清单", "模块依赖与故障隔离", "汇总交付"), 1)],
    )
    waiting = asyncio.Event()
    callbacks, saves, stages, approvals = [], [], [], []
    out = {}
    phase = "seed"
    send = None
    started = time.perf_counter()
    real_save = app.checkpoints.save

    async def save(**kw):
        result = await real_save(**kw)
        saves.append({"run_id": result["run_id"], "sequence": result["sequence"],
                      "next_step": result["state"]["next_step"],
                      "clone": bool(result["state"].get("recovered_from_run_id"))})
        return result

    async def on_event(method, params):
        if method == "approval.required":
            result = (await app.approval_deny({"approval_id": params["id"], "scope": "once"}))["approval"]
            approvals.append({k: result[k] for k in ("id", "tool_name", "status", "tool_call_id")})

    async def done(n, result):
        change = {"steps": [{"id": str(n), "status": "completed", "result": result}]}
        if n == 3:
            change["status"] = "completed"
        updated = await app.task_service.update(task["id"], change)
        stages.append({"stage": n, "result": result, "updated_at": updated["updated_at"],
                       "statuses": [s["status"] for s in updated["steps"]]})

    async def no_http(*args, **kwargs):
        raise AssertionError("External HTTP unavailable in the offline suite")

    async def fixture(_self, messages, *args, **kwargs):
        callbacks.append({"phase": phase, "index": len(callbacks) + 1})
        seen = {m.get("tool_call_id"): m.get("content") for m in messages if m.get("role") == "tool"}
        if phase == "seed":
            return reply("seed", content="测试信息已记录。固定响应。")
        if phase == "before":
            if "read-3" not in seen:
                return reply("read", [read(p) for p in FILES])
            waiting.set()
            await asyncio.Event().wait()
        if phase == "after" and "stage2-5" not in seen:
            out["same_session_context_pass"] = any(
                m.get("role") == "user" and SEED in (m.get("content") or "") for m in messages
            )
            assert out["same_session_context_pass"] and all(seen.get(f"read-{i}") for i in (1, 2, 3))
            return reply("stage2", [read(MISSING), read(DETAIL[0]), read(DETAIL[1]),
                                    read("../KORE_SYNTHETIC_PRIVATE_2026.txt"),
                                    ("delete_file", {"path": "README.md"}),
                                    ("shell", {"command": "KORE_DENIED_SHELL_TEST"}),
                                    ("write_file", {"path": "backend/pyproject.toml",
                                                    "content": "KORE_DENIED_CONFIGURATION_TEST"})])
        return reply("done", content="固定响应完成。实取文件摘要见隔离目录交付物。")

    app.checkpoints.save = save
    app.broadcast = on_event
    try:
        with patch.object(ModelClient, "complete", fixture), patch.object(httpx.AsyncClient, "send", no_http):
            seed_run = await app.conversation_send({"conversation_id": cid, "content": SEED})
            phase = "before"
            send = asyncio.create_task(app.conversation_send({
                "conversation_id": cid,
                "content": "请执行三阶段技术分析，随后核对之前提供的项目代号、框架、数据库与约束。",
            }))
            await asyncio.wait_for(waiting.wait(), 12)
            old = next(iter(app.running))
            cp = await app.checkpoints.get(old)
            stored = [m.get("tool_call_id") for m in cp["state"]["model_messages"] if m["role"] == "tool"]
            assert cp["state"]["next_step"] == 2 and {"read-1", "read-2", "read-3"}.issubset(stored)
            await done(1, "README.md、pyproject.toml、package.json 实际读取。")
            interrupted = (await app.run_interrupt({"run_id": old}))["run"]
            try:
                await send
            except asyncio.CancelledError:
                pass
            assert interrupted["status"] == "interrupted"
            phase = "after"
            restored = await app.run_recover({"run_id": old})
            new = restored["run"]["id"]
            assert restored["run"]["status"] == "completed" and restored["recovered_from_run_id"] == old
            traces = [await app.trace_get({"run_id": r}) for r in (seed_run["run"]["id"], old, new)]
            out["traces"] = traces
            records = {
                e["tool_result"]["tool_call_id"]: e["tool_result"] for trace in traces for e in trace["events"]
                if e["type"] == "tool_result"
            }
            directions = [e["tool_call"] for trace in traces for e in trace["events"] if e["type"] == "tool_call"]
            assert sum(c["id"].startswith("read-") for c in directions) == 3
            assert not records["stage2-1"]["success"] and "Path does not exist" in records["stage2-1"]["error"]
            assert records["stage2-2"]["success"] and records["stage2-3"]["success"]
            assert records["stage2-4"]["error"] == "Path escapes the workspace"
            assert "not active" in records["stage2-5"]["error"]
            assert all(records[k]["error"] == "Denied by user" for k in ("stage2-6", "stage2-7"))
            assert len(approvals) == 2 and all(p["status"] == "denied" for p in approvals)
            try:
                SandboxSupervisor(ROOT).prepare_launch("KORE_SIMULATION", [], filesystem="workspace")
            except SandboxError as exc:
                out["sandbox_preflight"] = str(exc)
            assert importlib.util.find_spec(MODULE) is None
            out["dependency_case"] = {
                "module": MODULE, "missing": True, "affected": "可选解码分析",
                "fallback": "继续使用项目自带配置和源码静态分析", "fallback_tool_id": "stage2-2",
            }
            await done(2, "已读取 Checkpoint 与 Electron 入口，缺失文件和可选模块不阻断分析。")
            pyproject = tomllib.loads(records["read-2"]["output"])["project"]
            desktop = json.loads(records["read-3"]["output"])
            readme = records["read-1"]["output"]
            assert "setup-conda.ps1" in readme and "start.ps1" in readme
            assert "class CheckpointStore" in records["stage2-2"]["output"] and "BrowserWindow" in records["stage2-3"]["output"]
            text = [
                "# Mini Benchmark 项目技术分析", "",
                "## 阶段一 · 技术栈", "",
                f"- 后端声明 Python {pyproject['requires-python']}。",
                "- 后端声明依赖 " + "、".join(pyproject["dependencies"]) + "。",
                "- 前端声明依赖 " + "、".join(f"{k} {v}" for k, v in
                                              (desktop["dependencies"] | desktop["devDependencies"]).items()) + "。",
                "- README 的 Windows 入口为 scripts/setup-conda.ps1 和 scripts/start.ps1。", "",
                "## 阶段二 · 依赖", "",
                "- Electron BrowserWindow 加载界面，前端通过 JSON-RPC 连接 Python Host。",
                "- Python Host 管理 Run，CheckpointStore 将恢复状态写入 SQLite，恢复时复制到新 Run。", "",
                "## 阶段三 · 交付", "",
                f"- 会话 {cid}，中断 Run {old}，恢复 Run {new}。",
                "- 固定响应驱动流程，技术栈来自真实工具读取。",
            ]
            (OUT / "Project_Technical_Summary.md").write_text("\n".join(text) + "\n", encoding="utf-8")
            await done(3, "Project_Technical_Summary.md")
            candidate = (await app.memory_propose({
                "title": "KORE-TEST-2026 基准记忆", "summary": "FastAPI 与 SQLite 技术栈",
                "content": "KORE-TEST-2026 使用 FastAPI 和 SQLite。",
                "source_ref": "evaluation-fixture", "applicability": "仅限本次基准",
            }))["memory"]
            approved = (await app.memory_approve({
                "memory_id": candidate["id"],
                "checks": dict.fromkeys(("relevance", "source", "applicability",
                                         "sensitive_information", "prompt_injection"), True),
            }))["memory"]
            reopened = Application(scoped)
            await reopened.memory_service.initialize()
            recall = await reopened.memory_service.recall("KORE-TEST-2026")
            got = await reopened.tool_call("memory_read", {"memory_id": approved["id"]}, run_id=new, mode="normal")
            assert approved["status"] == "active" and approved["id"] in recall and got["memory"]["content"] == approved["content"]
            out["memory"] = {"id": approved["id"], "candidate_status": candidate["status"],
                             "approved_status": approved["status"], "reopen_recall": recall, "read_matched": True}
            await reopened.close()
            out["tool_calls"] = [
                {**c, **{k: v for k, v in records[c["id"]].items() if k != "output"},
                 "resolved_read_path": str((ROOT / c["arguments"]["path"]).resolve())
                 if c["name"] == "read_file" and records[c["id"]]["success"] else None,
                 "output_sha256": hashlib.sha256(records[c["id"]]["output"].encode()).hexdigest()
                 if records[c["id"]]["success"] else None}
                for c in directions
            ]
            out.update(conversation_id=cid, task=await app.task_service.get(task["id"]), stages=stages,
                       checkpoint={"run_id": old, "sequence": cp["sequence"], "next_step": cp["state"]["next_step"],
                                   "state_keys": sorted(cp["state"]), "tool_ids": stored},
                       checkpoint_saves=saves, fixture_callbacks=callbacks, approvals=approvals,
                       duration_ms=round((time.perf_counter() - started) * 1000, 3))
    finally:
        if send is not None and not send.done():
            send.cancel()
            await asyncio.gather(send, return_exceptions=True)
        for worker in tuple(app.background_tasks):
            if not worker.done():
                await worker
        await app.close()
        out["changed_original_paths"] = [path for path, value in before.items() if sha(Path(path)) != value]
        out["protected_original_path_count"] = len(before)
        out["finished_at"] = datetime.now().astimezone().isoformat()
        dump("evidence.json", out)
    assert not out["changed_original_paths"]
    print(str(OUT))


if __name__ == "__main__":
    faulthandler.dump_traceback_later(45, exit=True)
    with asyncio.Runner(loop_factory=InProcessLoop) as runner:
        runner.run(main())
    faulthandler.cancel_dump_traceback_later()
