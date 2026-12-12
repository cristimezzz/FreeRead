"""混合检索：FTS5 关键词 + sqlite-vec 语义，RRF 融合为块级结果。见 docs/01-architecture.md §5.7。

嵌入来源不可用、文档还没嵌入或索引属于别的模型时只走关键词，响应的 modes 会说明。
以后的总结 / 问答通过 search_document 取上下文，每条命中都带 doc_id#block_id。
"""

import asyncio
import logging
from functools import lru_cache
from typing import Literal

import httpx
from pydantic import BaseModel
from sqlalchemy import select

from freeread.infra.db.engine import SessionFactory
from freeread.infra.db.models import BlockRow, DocumentRow, EmbeddingChunkRow
from freeread.infra.llm.errors import LLMError
from freeread.infra.search import fts
from freeread.infra.search.hybrid import rrf_merge
from freeread.infra.search.text import block_plain_text
from freeread.services.embed import EmbedService

log = logging.getLogger(__name__)

CANDIDATES = 50
Mode = Literal["fts", "vector"]
SearchMode = Literal["keyword", "hybrid"]


class SearchHit(BaseModel):
    doc_id: str
    block_id: str
    type: str
    page: int | None
    score: float
    sources: list[Mode]
    # 高亮片段：命中词前后为 \x02 / \x03
    snippet: str


class SearchResponse(BaseModel):
    query: str
    modes: list[Mode]
    hits: list[SearchHit]


class SearchService:
    def __init__(self, sessions: SessionFactory, embed: EmbedService) -> None:
        self._sessions = sessions
        self._embed = embed
        self._cached = lru_cache(maxsize=128)(self._search)

    async def search_document(
        self, doc_id: str, query: str, k: int = 20, mode: SearchMode = "hybrid"
    ) -> SearchResponse:
        query = query.strip()
        if not query:
            return SearchResponse(query=query, modes=[], hits=[])
        updated, status = await asyncio.to_thread(self._version, doc_id)
        version = (doc_id, updated, status, self._embed.index_version)
        q_vec = None
        if mode == "hybrid" and status in ("ready", "embedding"):
            try:
                result = await self._embed.embed_query(query, version)
                if result:
                    q_vec = result[0], tuple(result[1])
            except (LLMError, httpx.HTTPError, RuntimeError, ValueError, OSError):
                log.warning("query embedding failed; falling back to keyword search")
        return await asyncio.to_thread(self._cached, doc_id, query, q_vec, k, version)

    def _version(self, doc_id: str) -> tuple[str, str]:
        with self._sessions() as session:
            row = session.execute(
                select(DocumentRow.updated_at, DocumentRow.embed_status).where(
                    DocumentRow.doc_id == doc_id
                )
            ).one_or_none()
            if row is None:
                raise LookupError(f"文档 {doc_id} 不存在")
            return row.updated_at, row.embed_status

    def _search(
        self,
        doc_id: str,
        query: str,
        q_vec: tuple[str, tuple[float, ...]] | None,
        k: int,
        version: tuple,
    ) -> SearchResponse:
        with self._sessions() as s:
            fts_hits = fts.search(s, query, doc_id, CANDIDATES)
            rankings: dict[str, list[str]] = {"fts": [h.block_id for h in fts_hits]}
            modes: list[Mode] = ["fts"]

            state = self._embed.index.state(s) if q_vec else None
            if q_vec is not None and state is not None and state.model == q_vec[0]:
                vec_hits = self._embed.index.knn(s, list(q_vec[1]), CANDIDATES, doc_id)
                chunk_blocks = dict(
                    s.execute(
                        select(EmbeddingChunkRow.rowid, EmbeddingChunkRow.block_ids).where(
                            EmbeddingChunkRow.rowid.in_([h.chunk_rowid for h in vec_hits])
                        )
                    ).all()
                )
                rankings["vector"] = [
                    b for h in vec_hits for b in chunk_blocks.get(h.chunk_rowid, [])
                ]
                modes.append("vector")

            merged = rrf_merge(rankings)[:k]
            fields = [BlockRow.block_id, BlockRow.type, BlockRow.anchors]
            if "vector" in modes:
                fields.extend([BlockRow.text, BlockRow.inlines, BlockRow.html])
            blocks = {
                b.block_id: b
                for b in s.execute(
                    select(*fields).where(
                        BlockRow.doc_id == doc_id,
                        BlockRow.block_id.in_([key for key, _, _ in merged]),
                    )
                )
            }
        snippets = {h.block_id: h.snippet for h in fts_hits}
        terms = fts.query_terms(query)
        hits = []
        for block_id, score, sources in merged:
            b = blocks.get(block_id)
            if b is None:  # 块在嵌入之后被重新解析替换了
                continue
            snippet = snippets.get(block_id)
            if snippet is None:
                snippet = fts.highlight(block_plain_text(b.type, b.text, b.inlines, b.html), terms)
            hits.append(
                SearchHit(
                    doc_id=doc_id,
                    block_id=block_id,
                    type=b.type,
                    page=b.anchors[0]["page"] if b.anchors else None,
                    score=score,
                    sources=sources,
                    snippet=snippet,
                )
            )
        return SearchResponse(query=query, modes=modes, hits=hits)
