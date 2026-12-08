from __future__ import annotations
import hashlib
import json
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

from .database import Database
from .util import dumps, loads, now, uid
from .wiki import scan_knowledge

# 蒸馏函数类型：输入一段文本，异步返回字符串，用来把轨迹提炼成技能描述
DistillationModel = Callable[[str], Awaitable[str]]


class SkillLearningService:
    """从重复成功的工具轨迹提炼 Skill 候选；候选必须审核，不会自动启用。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def learn(
        self,
        run: dict[str, Any],
        *,
        model: DistillationModel | None = None,
        existing_skills: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """
        单条Run学习入口：从一次成功完成的执行轨迹，提取工具调用序列，生成/更新技能候选
        :param run: 一次Agent运行记录
        :param model: 可选，用于技能精炼蒸馏的LLM
        :param existing_skills: 已经上线的正式技能列表，用于判断重叠
        :return: 更新后的技能候选对象；不需要学习则返回None
        """
        # 过滤：只有completed完成态、非plan规划模式的run才参与学习
        if run.get("status") != "completed" or run.get("mode") == "plan":
            return None

        # KV标记，保证同一个run只会学习一次，幂等防重复
        processed_key = f"skill_learning_processed:{run['id']}"
        if await self.db.get_json(processed_key, False):
            return None

        # 读取本次run全部事件，按序列号顺序，拿到完整轨迹
        rows = await self.db.fetchall(
            "SELECT type,data_json FROM events WHERE run_id=? ORDER BY sequence",
            (run["id"],),
        )

        calls: list[dict[str, Any]] = []       # 存放本次run所有工具调用记录
        successful: set[str] = set()           # 存放成功的tool_call_id集合
        outcomes: dict[str, str] = {}          # tool_call_id -> 工具输出摘要

        for row in rows:
            event = loads(row["data_json"], {})
            # 捕获工具调用事件
            if row["type"] == "tool_call" and isinstance(event.get("tool_call"), dict):
                calls.append(event["tool_call"])
            # 捕获工具返回结果事件
            elif row["type"] == "tool_result":
                result = event.get("tool_result") or {}
                # 标记成功的调用，记录输出摘要
                if result.get("success") is not False and result.get("tool_call_id"):
                    call_id = str(result["tool_call_id"])
                    successful.add(call_id)
                    outcomes[call_id] = str(result.get("output") or "")[-1200:]

        # 过滤：只保留成功执行的工具调用
        calls = [call for call in calls if str(call.get("id")) in successful]

        # 过滤掉无意义工具：获取时间、读取记忆列表这类动作不构成流程
        useful = [call for call in calls if call.get("name") not in {"get_current_time", "memory_list"}]
        # 至少2个有效工具步骤，才认为是可复用工作流；单步动作不学
        if len(useful) < 2:
            await self.db.set_json(processed_key, True)
            return None

        # 提取工具名序列
        tool_names = [str(call.get("name") or "unknown") for call in useful]

        # 构造流程签名源：工具名 + 参数key集合（不关心参数具体值）
        signature_source = "\n".join(
            f"{call.get('name')}:{','.join(sorted((call.get('arguments') or {}).keys()))}"
            for call in useful
        )
        signature = hashlib.sha256(signature_source.encode()).hexdigest()

        # 查找相似候选：工具集合Jaccard≥0.8，归为同一个流程，复用旧候选id
        similar = await self._similar_candidate(tool_names)
        if similar is not None:
            signature = similar["id"]

        # 查询该签名对应的候选是否已经存在
        row = await self.db.fetchone("SELECT * FROM skill_candidates WHERE id=?", (signature,))
        stamp = now()

        if row:
            # 已有候选，更新统计信息
            candidate = loads(row["data_json"], {})
            # 已经审核通过/隔离的候选不再继续学习累加
            if candidate.get("status") in {"approved", "promoted", "quarantined"}:
                await self.db.set_json(processed_key, True)
                return None
            candidate["success_count"] = int(candidate.get("success_count", 1)) + 1
            candidate["last_run_id"] = run["id"]
            candidate["updated_at"] = stamp
            # 保留最近8条示例run，去重
            candidate["example_run_ids"] = list(dict.fromkeys([*candidate.get("example_run_ids", []), run["id"]]))[-8:]
        else:
            # 新建技能候选
            title = self._title(run.get("user_message", ""), tool_names)
            candidate = {
                "id": signature,
                "name": self._slug(title),
                "title": title,
                "description": f"Reusable workflow using: {', '.join(tool_names)}",
                "tool_sequence": tool_names,
                "tool_counts": dict(Counter(tool_names)),
                "evidence": [],
                "success_count": 1,
                "first_run_id": run["id"],
                "last_run_id": run["id"],
                "example_run_ids": [run["id"]],
                "created_at": stamp,
                "updated_at": stamp,
            }

        # 状态判定：成功样本≥2 → ready可审核；否则继续观察observing
        status = "ready" if candidate["success_count"] >= 2 else "observing"
        candidate["status"] = status
        # 生成兜底原始指令（不依赖LLM，只是罗列工具步骤）
        candidate["instructions"] = self._instructions(candidate, useful)
        # 保存审核用证据链
        candidate["evidence"] = self._evidence(useful, outcomes, run["id"])
        # 置信度公式：基础0.35 + 每次成功+0.2 + 步骤加分（最多5步），上限0.95
        candidate["confidence"] = min(0.95, 0.35 + candidate["success_count"] * 0.2 + min(len(useful), 5) * 0.05)
        # 判断和已有正式技能是新建还是迭代更新
        candidate["action"] = self._overlap_action(candidate, existing_skills or [])

        # ready状态并且传入蒸馏模型时，调用LLM精炼技能（增加校验、容错、适用范围）
        if status == "ready" and model is not None:
            distilled = await self._distill(candidate, model)
            if distilled:
                candidate.update(distilled)

        # 风险扫描：密钥、绝对路径等敏感内容标记
        candidate["risk_flags"] = scan_knowledge(
            "\n".join(str(candidate.get(key) or "") for key in ("title", "description", "instructions", "applicability"))
        )

        # 写入/更新候选表
        await self.db.execute(
            "INSERT INTO skill_candidates(id,status,data_json,created_at,updated_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET status=excluded.status,data_json=excluded.data_json,updated_at=excluded.updated_at",
            (signature, status, dumps(candidate), candidate["created_at"], stamp),
        )
        # 标记该run学习完成，不再重复处理
        await self.db.set_json(processed_key, True)
        return candidate

    async def scan_completed_runs(
        self, *, existing_skills: list[dict[str, Any]] | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """
        批量回溯历史已完成、还没有学习的Run，用于后台补跑学习
        :param existing_skills: 现有正式技能列表
        :param limit: 批次上限，内部限制最大500
        :return: 本次批次生成的候选列表
        """
        rows = await self.db.fetchall(
            "SELECT runs.* FROM runs LEFT JOIN kv ON kv.key='skill_learning_processed:' || runs.id "
            "WHERE runs.status='completed' AND runs.mode!='plan' AND kv.key IS NULL "
            "ORDER BY runs.created_at ASC LIMIT ?",
            (max(1, min(limit, 500)),),
        )
        candidates = []
        for row in rows:
            candidate = await self.learn(dict(row), existing_skills=existing_skills)
            if candidate:
                candidates.append(candidate)
            # 记录水位，方便断点续扫
            await self.db.set_json("skill_learning_watermark", {"run_id": row["id"], "created_at": row["created_at"]})
        return candidates

    async def _similar_candidate(self, tool_names: list[str]) -> dict[str, Any] | None:
        """
        查找相似候选：工具集合Jaccard相似度 >=0.8 判定为同一个流程
        :param tool_names: 当前流程工具名列表
        :return: 匹配到的候选，无匹配返回None
        """
        target = set(tool_names)
        if not target:
            return None
        # 只查未终审、未隔离的候选
        for candidate in await self.list(limit=200):
            if candidate.get("status") in {"approved", "promoted", "quarantined"}:
                continue
            existing = set(candidate.get("tool_sequence") or [])
            if existing:
                jaccard = len(target & existing) / len(target | existing)
                if jaccard >= 0.8:
                    return candidate
        return None

    @staticmethod
    def _evidence(calls: list[dict[str, Any]], outcomes: dict[str, str], run_id: str) -> list[dict[str, Any]]:
        """构造审核证据：保留工具名、参数key、输出摘要，不存完整大文本，最多保留12步"""
        result = []
        for call in calls[:12]:
            arguments = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
            result.append(
                {
                    "run_id": run_id,
                    "tool_name": str(call.get("name") or "unknown"),
                    "argument_names": sorted(str(key) for key in arguments)[:12],
                    "outcome_excerpt": outcomes.get(str(call.get("id")), "")[:500],
                }
            )
        return result

    @staticmethod
    def _overlap_action(candidate: dict[str, Any], existing_skills: list[dict[str, Any]]) -> dict[str, Any]:
        """
        计算候选和已有项目级技能的文本相似度，判断是新建还是更新已有技能
        分词Jaccard ≥0.55 → update，否则 create
        """
        candidate_terms = set(re.findall(r"[a-z0-9\u4e00-\u9fff]+", f"{candidate.get('title')} {candidate.get('description')}".lower()))
        best: tuple[float, str] | None = None
        for skill in existing_skills:
            if skill.get("scope") != "project":
                continue
            terms = set(re.findall(r"[a-z0-9\u4e00-\u9fff]+", f"{skill.get('name')} {skill.get('description')}".lower()))
            score = len(candidate_terms & terms) / max(1, len(candidate_terms | terms))
            if best is None or score > best[0]:
                best = (score, str(skill.get("name") or ""))
        if best and best[0] >= 0.55:
            return {"kind": "update", "skill_name": best[1], "overlap": round(best[0], 3)}
        return {"kind": "create", "skill_name": None, "overlap": round(best[0], 3) if best else 0.0}

    @staticmethod
    async def _distill(candidate: dict[str, Any], model: DistillationModel) -> dict[str, Any] | None:
        """
        LLM蒸馏：把原始轨迹证据提炼成精炼、带校验、带失败恢复的技能说明
        返回结构化json；解析失败、内容非法、含敏感信息返回None
        """
        prompt = (
            "Distill this repeated successful trace into a reusable skill. Do not include secrets, absolute paths, "
            "task-specific values, or claims unsupported by evidence. Return strict JSON with title, description, "
            "instructions, and applicability. Instructions must include verification and failure recovery.\n\n"
            + json.dumps(candidate, ensure_ascii=False)[:20_000]
        )
        try:
            raw = (await model(prompt)).strip()
            # 剔除markdown代码块标记
            if raw.startswith("```"):
                raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0]
            start, end = raw.find("{"), raw.rfind("}")
            payload = json.loads(raw[start : end + 1])
        except (ValueError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("instructions"), str):
            return None
        instructions = payload["instructions"].strip()
        # 长度校验
        if len(instructions) < 80 or len(instructions) > 12_000:
            return None
        # 敏感正则拦截：密钥、Bearer、绝对路径
        forbidden = re.compile(r"(?:api[_ -]?key|bearer\s+[a-z0-9]|[A-Z]:\\|/Users/)", re.I)
        if forbidden.search(instructions):
            return None
        return {
            "title": str(payload.get("title") or candidate["title"])[:120],
            "description": str(payload.get("description") or candidate["description"])[:500],
            "instructions": instructions,
            "applicability": str(payload.get("applicability") or "")[:1000],
            "distilled": True,
        }

    async def list(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """查询技能候选列表，支持按状态筛选"""
        if status:
            rows = await self.db.fetchall(
                "SELECT data_json FROM skill_candidates WHERE status=? ORDER BY updated_at DESC LIMIT ?",
                (status, max(1, min(limit, 500))),
            )
        else:
            rows = await self.db.fetchall(
                "SELECT data_json FROM skill_candidates ORDER BY updated_at DESC LIMIT ?",
                (max(1, min(limit, 500))),
            )
        return [loads(row["data_json"], {}) for row in rows]

    async def mark_promoted(self, candidate_id: str, skill_name: str) -> None:
        """审核通过后，晋升候选为正式可用Skill"""
        row = await self.db.fetchone("SELECT data_json FROM skill_candidates WHERE id=?", (candidate_id,))
        if not row:
            raise KeyError(candidate_id)
        candidate = loads(row["data_json"], {})
        if candidate.get("status") != "approved":
            raise ValueError("Skill candidate must be reviewed before installation")
        candidate.update(status="promoted", promoted_skill=skill_name, updated_at=now())
        await self.db.execute(
            "UPDATE skill_candidates SET status='promoted',data_json=?,updated_at=? WHERE id=?",
            (dumps(candidate), candidate["updated_at"], candidate_id),
        )

    async def get(self, candidate_id: str) -> dict[str, Any]:
        """根据id获取单条技能候选详情"""
        row = await self.db.fetchone("SELECT data_json FROM skill_candidates WHERE id=?", (candidate_id,))
        if not row:
            raise KeyError(candidate_id)
        return loads(row["data_json"], {})

    async def review(self, candidate_id: str, *, reviewer: str, checks: dict[str, bool]) -> dict[str, Any]:
        """
        人工审核ready状态候选，五项检查必须全部通过
        checks: relevance、source、applicability、sensitive_information、prompt_injection
        """
        required = {"relevance", "source", "applicability", "sensitive_information", "prompt_injection"}
        if not reviewer.strip() or not required.issubset(checks) or not all(checks[key] is True for key in required):
            raise ValueError("Reviewer and all five review checks are required")
        candidate = await self.get(candidate_id)
        if candidate["status"] != "ready":
            raise ValueError("Only a ready candidate can be reviewed")
        run_ids = candidate.get("example_run_ids") or []
        if not run_ids:
            raise ValueError("Candidate has no source runs")
        # 校验所有溯源run都是完成态
        for run_id in run_ids:
            row = await self.db.fetchone("SELECT status FROM runs WHERE id=?", (str(run_id),))
            if not row or row["status"] != "completed":
                raise ValueError("Candidate source run is missing or incomplete")
        # 复核风险
        candidate["risk_flags"] = scan_knowledge(
            "\n".join(str(candidate.get(key) or "") for key in ("title", "description", "instructions", "applicability"))
        )
        if any(candidate["risk_flags"].values()):
            raise ValueError("Candidate contains a secret or instruction pattern; quarantine it")
        candidate.update(status="approved", review={"reviewer": reviewer.strip(), "checks": checks, "reviewed_at": now()}, updated_at=now())
        await self.db.execute(
            "UPDATE skill_candidates SET status='approved',data_json=?,updated_at=? WHERE id=?",
            (dumps(candidate), candidate["updated_at"], candidate_id),
        )
        return candidate

    async def quarantine(self, candidate_id: str, *, reason: str) -> dict[str, Any]:
        """隔离风险候选，废弃不进入上线流程"""
        if not reason.strip():
            raise ValueError("A quarantine reason is required")
        candidate = await self.get(candidate_id)
        if candidate["status"] == "quarantined":
            return candidate
        candidate.update(status="quarantined", quarantine_reason=reason.strip(), updated_at=now())
        await self.db.execute(
            "UPDATE skill_candidates SET status='quarantined',data_json=?,updated_at=? WHERE id=?",
            (dumps(candidate), candidate["updated_at"], candidate_id),
        )
        return candidate

    @staticmethod
    def _title(user_message: str, tools: list[str]) -> str:
        """生成候选标题：优先用户消息，无消息则用工具名拼接"""
        text = re.sub(r"\s+", " ", user_message).strip()
        return (text[:72] if text else " → ".join(tools[:4])) or "learned workflow"

    @staticmethod
    def _slug(text: str) -> str:
        """生成简短英文标识slug，加uid后缀防重"""
        ascii_words = re.findall(r"[a-z0-9]+", text.lower())
        base = "-".join(ascii_words[:6]) or "learned-workflow"
        return f"{base[:48]}-{uid()[:6]}"

    @staticmethod
    def _instructions(candidate: dict[str, Any], calls: list[dict[str, Any]]) -> str:
        """兜底原始指令：不调用LLM，直接按顺序罗列工具调用步骤"""
        lines = [
            f"Use this workflow when the request matches: {candidate['title']}",
            "",
            "Follow these steps and validate each result before continuing:",
        ]
        for index, call in enumerate(calls, 1):
            args = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
            safe_keys = ", ".join(sorted(str(key) for key in args)[:8])
            suffix = f" (inputs: {safe_keys})" if safe_keys else ""
            lines.append(f"{index}. Call `{call.get('name', 'unknown')}`{suffix}.")
        lines.extend(["", "Never reuse secrets, absolute user paths, or task-specific values from the examples."])
        return "\n".join(lines)
