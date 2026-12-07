"""单篇论文问答（问答树）。见 docs/01-architecture.md §5.7、docs/m2/qa.md、docs/m3/qa-tree.md。

0. 位置：新问题挂在 parent_id 下（None 为新的根）；历史只取这条祖先链，兄弟分支互不可见；
1. 上下文，两种模式：
   - 全文模式：论文不超过 FULLTEXT_MAX token 且不是本地 Ollama 时，全文放进提示词前缀，
     同一篇论文的每次提问共享这段前缀（服务商前缀缓存），不检索；
   - 检索模式：当前问题（追问时拼上父节点问题与选中的文字）→ SearchService 混合检索 top-k 块，
     命中块加同章节邻块、摘要，按预算截断（domain/qa/context.py）；
2. 历史：祖先链渲染成真正的 user / assistant 轮次，只在末尾追加；
3. 生成：qa_answer@N，要求每个论断后用 [b_xxxx] 标注出处；流式输出；
4. 校验：先取出末行"标题：…"作为卡片标题（没有则为空，界面退回问题），再把不存在的编号从正文删除（domain/qa/citations.py），存库与展示的引用 100% 存在；
5. 存库：qa_sessions / qa_nodes，parent_id 指向父节点；重答（regenerate）跳过缓存。
按需调用；和翻译、总结一样要先确认向该 provider 发送文档内容。
"""

import asyncio
import re
import time
from collections.abc import AsyncGenerator
from typing import Any, Literal

from pydantic import BaseModel
from sqlalchemy import delete, func, select

from freeread.config import DataPaths
from freeread.domain.qa.citations import validate_answer
from freeread.domain.qa.context import ContextBlock, build_context, full_context
from freeread.infra.db.engine import SessionFactory
from freeread.infra.db.models import QANodeRow, QASessionRow
from freeread.infra.llm.default_gateway import DefaultGateway
from freeread.infra.llm.gateway import Message, TaskKind
from freeread.infra.llm.prompts import PromptRegistry
from freeread.infra.search.chunker import approx_tokens
from freeread.services.doc_blocks import LoadedDoc, load_doc
from freeread.services.llm_preflight import PreflightError, check_provider
from freeread.services.search import SearchService
from freeread.services.settings import SettingsService
from freeread.services.summary import source_blocks
from freeread.services.translate import _lang_name

PROMPT_ID = "qa_answer"
SEARCH_K = 12
CONTEXT_BUDGET = 4000  # token
FULLTEXT_MAX = 30000  # token；全文不超过这么多时整篇放进提示词前缀，不检索
HISTORY_TURNS = 3
HISTORY_ANSWER_CHARS = 2000
ANCHOR_CHARS = 500
TITLE_CHARS = 40
NODE_TITLE_CHARS = 16
_MARKER_RE = re.compile(r"\[(b_\d+)\]")
# 回答末行的卡片标题：标题：xxx（容忍 **标题**: / Title:）
_TITLE_LINE_RE = re.compile(
    r"(?:\A|\n)[ \t]*(?:\*\*)?(?:标题|Title)(?:\*\*)?[ \t]*[:：][ \t]*(.+?)[ \t]*\Z",
    re.IGNORECASE,
)


class QAError(PreflightError):
    """问答无法完成。除 preflight 的 code 外还有 bad_request / no_text / bad_output。"""


class QANodeOut(BaseModel):
    id: str
    session_id: str
    parent_id: str | None
    question: str
    # 模型给这一问一答起的短标题（问答树卡片用）；为空时界面用问题代替
    title: str
    # 引用写成 [b_0012]，都已校验存在于该文档
    answer: str
    citations: list[str]
    untraced: bool
    # invalid_ids / out_of_context / context_ids / modes / elapsed_ms
    stats: dict[str, Any]
    model: str
    prompt_version: str
    status: Literal["ok", "stale"]
    # 就此追问：父节点回答里选中的文字 {"text": ...}
    anchor: dict[str, Any] | None
    created_at: str


class QASessionOut(BaseModel):
    id: str
    doc_id: str
    title: str
    turns: int
    created_at: str
    updated_at: str


class QASessionDetail(QASessionOut):
    nodes: list[QANodeOut]


class QAContextOut(BaseModel):
    block_ids: list[str]
    # 检索方式：没有 vector 时说明语义索引还没建，界面提示下载嵌入模型；
    # full 表示论文较短，全文都给了模型，没有检索
    modes: list[Literal["fts", "vector", "full"]]


class QADelta(BaseModel):
    text: str


Event = tuple[Literal["context", "delta", "answer"], BaseModel]


class QAService:
    def __init__(
        self,
        sessions: SessionFactory,
        paths: DataPaths,
        settings: SettingsService,
        gateway: DefaultGateway,
        prompts: PromptRegistry,
        search: SearchService,
    ) -> None:
        self._sessions = sessions
        self._paths = paths
        self._settings = settings
        self._gateway = gateway
        self._prompts = prompts
        self._search = search
        # 透传给 provider 的额外请求参数（评测脚本用，见 SummaryService.llm_opts）
        self.llm_opts: dict[str, Any] = {}
        # 全文不超过这么多 token 时走全文模式；0 表示总是检索（评测脚本、测试可改）
        self.fulltext_max = FULLTEXT_MAX

    def _long_context(self, provider_id: str) -> bool:
        """本地 Ollama 的上下文窗口通常只有几千 token，放不下全文。"""
        config = next((p for p in self._settings.get().providers if p.id == provider_id), None)
        return config is not None and config.kind != "ollama"

    # ------------------------------------------------------------ 会话

    def load(self, doc_id: str) -> LoadedDoc:
        """API 预检用：文档不存在 LookupError，未解析完成 DocumentNotReady。"""
        return load_doc(self._sessions, self._paths, doc_id)

    def list_sessions(self, doc_id: str) -> list[QASessionOut]:
        with self._sessions() as s:
            turns = (
                select(func.count(QANodeRow.id))
                .where(QANodeRow.session_id == QASessionRow.id)
                .scalar_subquery()
            )
            rows = s.execute(
                select(QASessionRow, turns)
                .where(QASessionRow.doc_id == doc_id)
                .order_by(QASessionRow.updated_at.desc())
            ).all()
            return [_session_out(r, n) for r, n in rows]

    def create_session(self, doc_id: str, title: str = "") -> QASessionOut:
        with self._sessions.begin() as s:
            row = QASessionRow(doc_id=doc_id, scope=f"doc:{doc_id}", title=title)
            s.add(row)
            s.flush()
            return _session_out(row, 0)

    def get_session(self, session_id: str) -> QASessionDetail:
        with self._sessions() as s:
            row = s.get(QASessionRow, session_id)
            if row is None:
                raise LookupError(f"对话 {session_id} 不存在")
            nodes = [_node_out(n) for n in self._nodes(s, session_id)]
            return QASessionDetail(**_session_out(row, len(nodes)).model_dump(), nodes=nodes)

    def delete_session(self, session_id: str) -> bool:
        with self._sessions.begin() as s:
            return s.execute(delete(QASessionRow).where(QASessionRow.id == session_id)).rowcount > 0

    def delete_node(self, node_id: str) -> int:
        """删除一个节点及其整棵子树，返回删除的节点数（0 表示不存在）。"""
        with self._sessions.begin() as s:
            row = s.get(QANodeRow, node_id)
            if row is None:
                return 0
            children: dict[str | None, list[str]] = {}
            for n in self._nodes(s, row.session_id):
                children.setdefault(n.parent_id, []).append(n.id)
            doomed, stack = [], [node_id]
            while stack:
                cur = stack.pop()
                doomed.append(cur)
                stack.extend(children.get(cur, []))
            s.execute(delete(QANodeRow).where(QANodeRow.id.in_(doomed)))
            return len(doomed)

    @staticmethod
    def _nodes(s, session_id: str) -> list[QANodeRow]:
        return list(
            s.scalars(
                select(QANodeRow)
                .where(QANodeRow.session_id == session_id)
                .order_by(QANodeRow.created_at, QANodeRow.id)
            )
        )

    # ------------------------------------------------------------ 提问

    async def ask(
        self,
        session_id: str,
        question: str,
        lang: str | None = None,
        *,
        parent_id: str | None = None,
        anchor: str | None = None,
        regenerate: bool = False,
    ) -> AsyncGenerator[Event, None]:
        """在 parent_id 下提问（None 为新的根）。regenerate：重答同一问题，不用缓存。"""
        started = time.perf_counter()
        question = question.strip()
        if not question:
            raise QAError("bad_request", "问题不能为空")
        anchor = " ".join((anchor or "").split())[:ANCHOR_CHARS] or None
        session = await asyncio.to_thread(self.get_session, session_id)
        by_id = {n.id: n for n in session.nodes}
        if parent_id is not None and parent_id not in by_id:
            raise QAError("bad_request", "要追问的节点不在这个对话里")
        lang = lang or self._settings.get().target_lang
        doc = await asyncio.to_thread(self.load, session.doc_id)
        provider_id, model = check_provider(self._gateway, self._settings, TaskKind.QA)
        prompt = self._prompts.get(PROMPT_ID)

        previous = _ancestors(by_id, parent_id)[-HISTORY_TURNS:]
        blocks = [ContextBlock(b.id, b.type, b.section_id, b.text) for b in source_blocks(doc)]
        full = full_context(blocks, doc.section_titles, approx_tokens)
        modes: list[str]
        if full.block_ids and full.tokens <= self.fulltext_max and self._long_context(provider_id):
            # 全文模式：全文在提示词前缀里，同一篇论文的每次提问共享（服务商前缀缓存），不必检索
            context, modes = full, ["full"]
        else:
            query = " ".join(
                [
                    question,
                    *([previous[-1].question] if previous else []),
                    *([anchor] if anchor else []),
                ]
            )
            found = await self._search.search_document(doc.doc_id, query, k=SEARCH_K)
            context = build_context(
                [h.block_id for h in found.hits],
                blocks,
                doc.section_titles,
                approx_tokens,
                CONTEXT_BUDGET,
            )
            modes = list(found.modes)
        if not context.block_ids:
            # 扫描版等没有文字层的 PDF：不必调用模型（它只会说没有原文）
            raise QAError("no_text", "这篇论文没有可检索的正文（可能是扫描版 PDF），暂时无法问答")
        yield "context", QAContextOut(block_ids=context.block_ids, modes=modes)

        # 追问链是真正的多轮消息，只在末尾追加：上一问的请求是这一问的前缀
        history: list[Message] = []
        for n in previous:
            history.append(
                prompt.user_message(anchor=(n.anchor or {}).get("text"), question=n.question)
            )
            answer = n.answer[:HISTORY_ANSWER_CHARS]
            history.append(
                Message("assistant", f"{answer}\n标题：{n.title}" if n.title else answer)
            )
        is_full = modes == ["full"]
        messages = prompt.render(
            history=history,
            target_lang=_lang_name(lang),
            title=doc.title,
            fulltext=context.text if is_full else "",
            context="" if is_full else context.text,
            anchor=anchor,
            question=question,
        )
        opts = {**self.llm_opts, **({"use_cache": False} if regenerate else {})}
        parts: list[str] = []
        async for chunk in self._gateway.stream(
            TaskKind.QA, messages, prompt_id=prompt.ref, doc_id=doc.doc_id, **opts
        ):
            if chunk.delta:
                parts.append(chunk.delta)
                yield "delta", QADelta(text=chunk.delta)
        raw, node_title = _split_title("".join(parts).strip())
        if not raw:
            raise QAError("bad_output", "模型没有返回内容")

        checked = validate_answer(raw, {b.block_id for b in doc.blocks}, set(context.block_ids))
        stats = {
            "invalid_ids": checked.invalid_ids,
            "out_of_context": checked.out_of_context,
            "context_ids": context.block_ids,
            "modes": modes,
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }
        node = await asyncio.to_thread(
            self._save,
            session_id,
            parent_id,
            {"text": anchor} if anchor else None,
            question,
            node_title,
            checked.text,
            checked.citations,
            stats,
            f"{provider_id}/{model}",
            prompt.ref,
        )
        yield "answer", node

    def _save(
        self,
        session_id: str,
        parent_id: str | None,
        anchor: dict[str, Any] | None,
        question: str,
        title: str,
        answer: str,
        citations: list[str],
        stats: dict[str, Any],
        model: str,
        prompt_version: str,
    ) -> QANodeOut:
        with self._sessions.begin() as s:
            row = QANodeRow(
                session_id=session_id,
                parent_id=parent_id,
                anchor=anchor,
                question=question,
                title=title,
                answer=answer,
                citations=citations,
                stats=stats,
                model=model,
                prompt_version=prompt_version,
            )
            s.add(row)
            s.flush()  # 填上 created_at
            session = s.get(QASessionRow, session_id)
            if session is not None:
                session.title = session.title or title or _title(question)
                session.updated_at = row.created_at
            return _node_out(row)


# ---------------------------------------------------------------- 辅助


def _ancestors(by_id: dict[str, QANodeOut], node_id: str | None) -> list[QANodeOut]:
    """node_id 及其祖先，从根到 node_id；None 为空链。"""
    chain: list[QANodeOut] = []
    seen: set[str] = set()
    while node_id is not None and node_id in by_id and node_id not in seen:
        seen.add(node_id)
        chain.append(by_id[node_id])
        node_id = by_id[node_id].parent_id
    return chain[::-1]


def _split_title(raw: str) -> tuple[str, str]:
    """取出回答末行的"标题：…"，返回（去掉标题行的回答，标题）。没有标题行时标题为空。"""
    m = _TITLE_LINE_RE.search(raw)
    if m is None:
        return raw, ""
    title = _MARKER_RE.sub("", m.group(1)).strip().strip("\"'“”「」《》*").strip()
    return raw[: m.start()].rstrip(), title[:NODE_TITLE_CHARS]


def _title(question: str) -> str:
    q = " ".join(question.split())
    return q if len(q) <= TITLE_CHARS else q[: TITLE_CHARS - 1] + "…"


def _session_out(row: QASessionRow, turns: int) -> QASessionOut:
    return QASessionOut(
        id=row.id,
        doc_id=row.doc_id,
        title=row.title,
        turns=turns,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _node_out(row: QANodeRow) -> QANodeOut:
    return QANodeOut(
        id=row.id,
        session_id=row.session_id,
        parent_id=row.parent_id,
        question=row.question,
        title=row.title,
        answer=row.answer,
        citations=list(row.citations or []),
        untraced=not row.citations,
        stats=row.stats or {},
        model=row.model,
        prompt_version=row.prompt_version,
        status=row.status,
        anchor=row.anchor,
        created_at=row.created_at,
    )


def migrate_qa(s, doc_id: str, mapping: dict[str, str]) -> int:
    """重新解析后改写答案里的引用（与译文、总结迁移同一事务，见 ParseService._store）。

    映射不上的标记删掉；有引用丢失的那一轮标 stale。返回标 stale 的轮数。
    """
    stale = 0
    nodes = s.scalars(
        select(QANodeRow)
        .join(QASessionRow, QASessionRow.id == QANodeRow.session_id)
        .where(QASessionRow.doc_id == doc_id)
    )
    for row in nodes:
        lost = False

        def repl(m: re.Match[str]) -> str:
            nonlocal lost
            new = mapping.get(m.group(1))
            if new is None:
                lost = True
                return ""
            return f"[{new}]"

        row.answer = _MARKER_RE.sub(repl, row.answer)
        old = list(row.citations or [])
        row.citations = [mapping[c] for c in old if c in mapping]
        if lost or len(row.citations) < len(old):
            row.status = "stale"
            stale += 1
    return stale
