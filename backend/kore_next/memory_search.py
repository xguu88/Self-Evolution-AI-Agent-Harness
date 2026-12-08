from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Sequence
from typing import Protocol

import httpx

from .database import Database
from .util import loads


class EmbeddingAdapter(Protocol):
    @property
    def model_name(self) -> str: ...

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    async def embed_query(self, text: str) -> list[float]: ...


class OpenAIEmbeddingAdapter:
    """Independent OpenAI-compatible embedding endpoint; chat model settings are not reused."""

    def __init__(self, *, base_url: str, api_key: str, model: str):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model_name = model

    async def _embed(self, texts: Sequence[str]) -> list[list[float]]:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                f"{self.base_url}/embeddings",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={"model": self.model_name, "input": list(texts)},
            )
            response.raise_for_status()
            data = sorted(response.json()["data"], key=lambda item: item["index"])
            if len(data) != len(texts):
                raise ValueError("Embedding response length mismatch")
            return [[float(value) for value in item["embedding"]] for item in data]

#**每批最多 16 条文本**，避免单次请求太长、超出服务商限制、超时。
    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        result: list[list[float]] = []
        for start in range(0, len(texts), 16):
            result.extend(await self._embed(texts[start : start + 16]))
        return result

    async def embed_query(self, text: str) -> list[float]:
        return (await self._embed([text]))[0]


#余弦相似度函数
def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    norm_left = math.sqrt(sum(value * value for value in left))
    norm_right = math.sqrt(sum(value * value for value in right))
    if not norm_left or not norm_right:
        return 0.0
    return sum(a * b for a, b in zip(left, right, strict=True)) / (norm_left * norm_right)


class MemorySearch:
    def __init__(self, db: Database, embedding: EmbeddingAdapter | None = None):
        self.db = db
        self.embedding = embedding

    # 全量重建索引，先清空索引，再从主记忆表 `memories` 重新灌入，**一次性重建整套检索视图**
    async def rebuild(self) -> None:
        """The FTS table is disposable; rebuild it from reviewed active records."""
        rows = await self.db.fetchall("SELECT data_json FROM memories WHERE status='active'")
        async with self.db.connect() as db:
            await db.execute("DELETE FROM memories_fts")
            for row in rows:
                memory = loads(row["data_json"], {})
                if memory.get("review"):
                    await db.execute(
                        "INSERT INTO memories_fts(id,title,summary,content) VALUES(?,?,?,?)",
                        (memory["id"], memory.get("title", ""), memory.get("summary", ""), memory.get("content", "")),
                    )
            await db.execute("DELETE FROM memory_vectors WHERE id NOT IN (SELECT id FROM memories WHERE status='active')")
            await db.commit()

#单条记忆增量同步索引，新增 / 修改 / 禁用一条记忆时调用：
    async def sync(self, memory: dict) -> None:
        async with self.db.connect() as db:
            await db.execute("DELETE FROM memories_fts WHERE id=?", (memory["id"],))
            if memory.get("status") == "active" and memory.get("review"):
                await db.execute(
                    "INSERT INTO memories_fts(id,title,summary,content) VALUES(?,?,?,?)",
                    (memory["id"], memory.get("title", ""), memory.get("summary", ""), memory.get("content", "")),
                )
            else:
                await db.execute("DELETE FROM memory_vectors WHERE id=?", (memory["id"],))
            await db.commit()

    """
    1. 对 query 做清洗截断，最多 1600 字符；分词，区分长词（>=3）、双字词；
    2. 【FTS 召回】
       - 长词：用 FTS MATCH + BM25 排序，关键词加引号，规避 FTS 特殊语法注入；
       - 双字词：FTS 有些版本不支持短词，降级为 `LIKE %term%` 模糊匹配；
       - 最多捞 30 条 FTS 候选；
       - 加 try-catch：老版本 SQLite 不支持 trigram FTS 也不会崩；
    3. 【向量召回】（embedding 存在才走）
       - 先调用 `_ensure_vectors` 补齐缺失向量；
       - 生成 query 向量，遍历库里面所有向量，计算余弦相似度；
       - 阈值 0.25，取 top30；
       - 捕获所有网络异常：embedding 服务挂了、超时、返回错误 → 直接跳过向量分支，**只保留 FTS，保证 Agent 继续跑**（这个是生产级容错）
    4. 【分数融合：RRF 倒数排名融合
    """
    async def recall(self, query: str, *, limit: int = 5) -> list[dict]:
        query = query.strip()[:1600]
        if not query:
            return []
        # Quoted terms prevent FTS syntax in user text from becoming a MATCH expression.
        all_terms = re.findall(r"\w+", query.casefold())[:32]
        terms = [term for term in all_terms if len(term) >= 3][:24]
        short_terms = [term for term in all_terms if len(term) == 2][:8]
        fts_ids: list[str] = []
        if terms:
            match = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)
            try:
                rows = await self.db.fetchall(
                    "SELECT id FROM memories_fts WHERE memories_fts MATCH ? ORDER BY bm25(memories_fts) LIMIT 30",
                    (match,),
                )
                fts_ids = [row["id"] for row in rows]
            except Exception:
                # Old SQLite builds may lack trigram FTS; vector search can still work.
                pass
        for term in short_terms:
            escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            rows = await self.db.fetchall(
                "SELECT id FROM memories_fts WHERE title LIKE ? ESCAPE '\\' OR summary LIKE ? ESCAPE '\\' "
                "OR content LIKE ? ESCAPE '\\' LIMIT 30",
                (f"%{escaped}%",) * 3,
            )
            fts_ids.extend(row["id"] for row in rows if row["id"] not in fts_ids)
        vector_ids: list[str] = []
        if self.embedding:
            try:
                await self._ensure_vectors()
                query_vector = await self.embedding.embed_query(query)
                rows = await self.db.fetchall("SELECT id,vector_json FROM memory_vectors WHERE model=?", (self.embedding.model_name,))
                ranked = sorted(
                    ((row["id"], _cosine(query_vector, json.loads(row["vector_json"]))) for row in rows),
                    key=lambda item: item[1], reverse=True,
                )
                vector_ids = [memory_id for memory_id, score in ranked[:30] if score >= 0.25]
            except (httpx.HTTPError, ValueError, KeyError, TypeError, OSError):
                # Embedding outages must not interrupt a Run.
                pass
        scores: dict[str, float] = {}
        for weight, ids in ((1.0, fts_ids), (1.0, vector_ids)):
            for rank, memory_id in enumerate(ids, 1):
                scores[memory_id] = scores.get(memory_id, 0.0) + weight / (60 + rank)
        if not scores:
            return []
        rows = await self.db.fetchall("SELECT data_json FROM memories WHERE status='active'")
        active = {
            item["id"]: item for row in rows
            if (item := loads(row["data_json"], {})).get("review") and item.get("id") in scores
        }
        return sorted(active.values(), key=lambda item: (-scores[item["id"]], item["id"]))[:limit]

#基于 sha256 哈希做增量更新，判断向量是否改变，如果不改变不重复算向量！
    async def _ensure_vectors(self) -> None:
        assert self.embedding is not None
        rows = await self.db.fetchall("SELECT data_json FROM memories WHERE status='active'")
        stored = {
            row["id"]: row for row in await self.db.fetchall("SELECT id,model,content_hash FROM memory_vectors")
        }
        pending = []
        for row in rows:
            memory = loads(row["data_json"], {})
            if not memory.get("review"):
                continue
            content = "\n".join(str(memory.get(key) or "") for key in ("title", "summary", "content"))[:12000]
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            indexed = stored.get(memory["id"])
            if not indexed or indexed["model"] != self.embedding.model_name or indexed["content_hash"] != digest:
                pending.append((memory["id"], content, digest))
        for start in range(0, len(pending), 16):
            batch = pending[start : start + 16]
            vectors = await self.embedding.embed_documents([item[1] for item in batch])
            if len(vectors) != len(batch):
                raise ValueError("Embedding response length mismatch")
            async with self.db.connect() as db:
                for (memory_id, _, digest), vector in zip(batch, vectors, strict=True):
                    await db.execute(
                        "INSERT INTO memory_vectors(id,model,content_hash,vector_json) VALUES(?,?,?,?) "
                        "ON CONFLICT(id) DO UPDATE SET model=excluded.model,content_hash=excluded.content_hash,vector_json=excluded.vector_json",
                        (memory_id, self.embedding.model_name, digest, json.dumps(vector)),
                    )
                await db.commit()
