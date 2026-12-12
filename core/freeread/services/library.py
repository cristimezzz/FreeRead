"""文献库：Zotero 同步与手动导入 PDF。见 docs/01-architecture.md §5.1。

- Zotero 条目以 zotero_key 为外部主键 upsert；Zotero 端消失的条目标记 archived，不物理删除。
- 数据源由设置决定：本地 API，或 zotero.sqlite 快照；auto 优先本地 API，不可用（含读到一半断开）
  时改读快照，见 docs/m2/zotero-sync.md。
- 增量同步：数据源支持时只拉上次版本之后变化的条目，另取一次现存 key 列表，不在其中的归档；
  没有上次版本、版本为 0（没用 Zotero 云同步时版本不增长）、距上次全量超过 FULL_SYNC_EVERY、
  用户要求完全同步、或数据源取不到 key 列表时做全量。
- 每个 PDF 按 sha256 去重为一个 document（doc_id = d_ + sha256 前 16 位），待解析的建 parse 任务。
- Zotero 附件原地引用；手动导入的 PDF 复制到 documents/<doc_id>/source.pdf。
"""

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal, TypeVar

from pydantic import BaseModel
from sqlalchemy import Row, String, delete, func, insert, select, text, update
from sqlalchemy.orm import Session

from freeread.config import DataPaths
from freeread.infra.db.base import new_ulid, utcnow
from freeread.infra.db.engine import SessionFactory
from freeread.infra.db.models import (
    AttachmentRow,
    CollectionRow,
    DocumentRow,
    ItemCollectionRow,
    ItemRow,
    ItemTagRow,
    JobRow,
    SyncStateRow,
)
from freeread.infra.jobs.queue import JobOut, JobQueue, JobStatus
from freeread.infra.jobs.worker import JobContext
from freeread.infra.parsers.pymupdf_fast import PYMUPDF_LOCK
from freeread.infra.zotero.base import (
    Collection,
    Item,
    ZoteroConnector,
    ZoteroUnavailableError,
)

log = logging.getLogger(__name__)

ZOTERO_LOCAL_SOURCE = "zotero_local"
SOURCE_LABELS = {"zotero_local": "本地 API", "zotero_sqlite": "数据库快照"}
FULL_SYNC_EVERY = timedelta(days=7)
PDF_MAGIC = b"%PDF-"
HASH_CHUNK = 1 << 20
SQL_BATCH_SIZE = 250
IMPORT_WRITE_SIZE = 25
_import_readers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="pdf-import")

T = TypeVar("T")


def _batches(values: list[T], size: int = SQL_BATCH_SIZE) -> Iterator[list[T]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


ConnectorFactory = Callable[[], ZoteroConnector]
Progress = Callable[[float, str | None], Awaitable[None]]


class InvalidImportError(ValueError):
    """导入的文件不存在或不是 PDF。"""


ItemSort = Literal["added", "title", "year"]


class CollectionOut(BaseModel):
    """扁平列表，前端按 parent_id 组装分类树。"""

    id: str
    zotero_key: str | None
    name: str
    parent_id: str | None
    item_count: int  # 直接属于该分类的有效条目数（不含子分类）


class DocRef(BaseModel):
    attachment_id: str
    doc_id: str | None
    filename: str
    parse_status: str | None  # pending | parsing | ready | failed
    file_exists: bool  # 本地 PDF 是否还在（Zotero 端删除后、下次同步前为 False）


class ItemOut(BaseModel):
    id: str
    zotero_key: str | None
    item_type: str
    title: str
    authors: list[dict[str, Any]]
    year: int | None
    venue: str | None
    doi: str | None
    status: str
    created_at: str
    documents: list[DocRef]


class ItemDetail(ItemOut):
    abstract: str | None = None
    tags: list[str] = []
    collection_ids: list[str] = []
    extra: dict[str, Any] = {}


class ItemPage(BaseModel):
    items: list[ItemOut]
    total: int


class SyncStateOut(BaseModel):
    source: str
    last_version: int | None
    last_synced_at: str | None
    last_full_sync_at: str | None


@dataclass
class SyncResult:
    source: str = ZOTERO_LOCAL_SOURCE
    full: bool = True
    added: int = 0
    updated: int = 0
    archived: int = 0
    collections: int = 0
    missing_files: int = 0
    removed_files: int = 0
    parse_jobs: list[str] = field(default_factory=list)
    # auto 模式下没用上本地 API 的原因（改读了数据库快照）
    fallback_reason: str | None = None

    def summary(self) -> str:
        how = f"{'全量' if self.full else '增量'}（{SOURCE_LABELS.get(self.source, self.source)}）"
        text = (
            f"{how}：新增 {self.added}，更新 {self.updated}，归档 {self.archived}，"
            f"缺失文件 {self.missing_files}，移除附件 {self.removed_files}，"
            f"待解析 {len(self.parse_jobs)}"
        )
        if self.fallback_reason:
            text += f"。本地 API 不可用（{self.fallback_reason}），已改读数据库快照"
        return text


@dataclass
class _ResolvedItem:
    item: Item
    pdfs: list[tuple[str, Path]]  # (attachment key, 本地路径)


@dataclass
class _SyncRead:
    collections: list[Collection]
    source: str
    since: int | None
    live: set[str] | None
    resolved: list[_ResolvedItem]
    missing: int
    version: int | None


@dataclass
class _StagedPdf:
    source: Path
    copy: Path
    sha256: str


def _stage_pdf(src: Path, dest: Path) -> _StagedPdf | InvalidImportError:
    try:
        if not src.is_file():
            return InvalidImportError(f"文件不存在：{src}")
        with src.open("rb") as source:
            prefix = source.read(len(PDF_MAGIC))
            if prefix != PDF_MAGIC:
                return InvalidImportError(f"不是 PDF 文件：{src.name}")
            digest = hashlib.sha256(prefix)
            with dest.open("wb") as staged:
                staged.write(prefix)
                while chunk := source.read(HASH_CHUNK):
                    digest.update(chunk)
                    staged.write(chunk)
    except (OSError, ValueError) as exc:
        return InvalidImportError(f"无法读取或暂存 {src.name}：{exc}")
    return _StagedPdf(src, dest, digest.hexdigest())


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(HASH_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def doc_id_for(sha256: str) -> str:
    return f"d_{sha256[:16]}"


def authors_from_creators(creators: list[dict]) -> list[dict]:
    out = []
    for c in creators:
        if c.get("name"):
            out.append({"name": c["name"], "type": c.get("creatorType", "author")})
        else:
            out.append(
                {
                    "first": c.get("firstName", ""),
                    "last": c.get("lastName", ""),
                    "type": c.get("creatorType", "author"),
                }
            )
    return out


class LibraryService:
    def __init__(
        self,
        sessions: SessionFactory,
        paths: DataPaths,
        jobs: JobQueue,
        connector_factory: ConnectorFactory,
    ) -> None:
        self._sessions = sessions
        self._paths = paths
        self._jobs = jobs
        self.connector_factory = connector_factory

    # ------------------------------------------------------------ 任务

    def request_sync(self, collection_key: str | None = None, full: bool = False) -> JobOut:
        """建 sync 任务；已有排队中 / 运行中的 sync 时直接返回它。"""
        active = self._jobs.list([JobStatus.QUEUED, JobStatus.RUNNING], kind="sync", limit=1)
        if active:
            return active[0]
        return self._jobs.enqueue("sync", {"collection_key": collection_key, "full": full})

    async def run_sync_job(self, ctx: JobContext) -> None:
        payload = ctx.job.payload
        result = await self.sync_zotero(
            payload.get("collection_key"), ctx.report, full=bool(payload.get("full"))
        )
        await ctx.report(1.0, result.summary())

    def sync_states(self) -> list[SyncStateOut]:
        with self._sessions() as s:
            return [
                SyncStateOut.model_validate(r, from_attributes=True)
                for r in s.scalars(select(SyncStateRow).order_by(SyncStateRow.source))
            ]

    # ------------------------------------------------------------ Zotero 同步

    async def sync_zotero(
        self,
        collection_key: str | None = None,
        progress: Progress | None = None,
        *,
        full: bool = False,
    ) -> SyncResult:
        """同步元数据（能增量时增量）；只为 collection_key（含子分类）下的条目建解析任务，
        None 表示全部。full=True 强制全量。"""

        async def report(p: float, msg: str) -> None:
            if progress:
                await progress(p, msg)

        connector = self.connector_factory()
        try:
            try:
                read = await self._read(connector, full, report)
            except ZoteroUnavailableError as e:
                # auto 模式下本地 API 读到一半不可用（比如 Zotero 被退出了）：改读数据库，从头重读
                fall_back = getattr(connector, "fall_back", None)
                if not fall_back or not fall_back(str(e)):
                    raise
                log.warning("Zotero 本地 API 读取中断，改读数据库快照：%s", e)
                read = await self._read(connector, full, report)
        finally:
            aclose = getattr(connector, "aclose", None)
            if aclose:
                await aclose()

        await report(0.6, "写入文献库")
        result = await asyncio.to_thread(
            self._apply_sync,
            read.collections,
            read.resolved,
            collection_key,
            read.version,
            source=read.source,
            full=read.since is None,
            live_keys=read.live,
        )
        result.missing_files = read.missing
        result.fallback_reason = getattr(connector, "fallback_reason", None)
        return result

    async def _read(self, connector: ZoteroConnector, full: bool, report: Progress) -> "_SyncRead":
        """从数据源读出分类、条目和附件路径（不写库）。"""
        await report(0.05, "读取 Zotero 分类")
        # 第一次读取时才确定数据源（auto 模式下本地 API 不可用会换成快照）
        collections = await connector.list_collections()
        source = getattr(connector, "source_id", ZOTERO_LOCAL_SOURCE)
        since = None if full else self._since(source, connector)
        live: set[str] | None = None
        if since is not None:
            live = await connector.list_keys()
            if live is None:  # 数据源查不到删除：这次做全量
                since = None
        await report(0.2, "读取 Zotero 条目" if since is None else "读取变化的条目")
        items = await connector.list_items(since)
        await report(0.5, "解析附件路径")
        resolved = []
        missing = 0
        for item in items:
            pdfs = []
            for att in item.attachments:
                if att.content_type != "application/pdf":
                    continue
                path = await connector.resolve_attachment(item, att)
                if path is None:
                    missing += 1
                else:
                    pdfs.append((att.key, path))
            resolved.append(_ResolvedItem(item, pdfs))
        return _SyncRead(
            collections=collections,
            source=source,
            since=since,
            live=live,
            resolved=resolved,
            missing=missing,
            version=getattr(connector, "library_version", None),
        )

    def _since(self, source: str, connector: ZoteroConnector) -> int | None:
        """可以增量时返回上次同步的库版本，否则 None（全量）。"""
        if not getattr(connector, "incremental", False):
            return None
        with self._sessions() as s:
            state = s.get(SyncStateRow, source)
            if state is None or not state.last_version or not state.last_full_sync_at:
                return None
            last_full = datetime.fromisoformat(state.last_full_sync_at)
            if datetime.now(UTC) - last_full > FULL_SYNC_EVERY:
                return None
            return state.last_version

    def _apply_sync(
        self,
        collections: list[Collection],
        resolved: list[_ResolvedItem],
        collection_key: str | None,
        library_version: int | None,
        *,
        source: str = ZOTERO_LOCAL_SOURCE,
        full: bool = True,
        live_keys: set[str] | None = None,
    ) -> SyncResult:
        result = SyncResult(source=source, full=full, collections=len(collections))
        hashes = self._hash_attachments(resolved)
        seen = {r.item.key for r in resolved}
        live_attachments = {key for r in resolved for key, _ in r.pdfs}
        with self._sessions.begin() as s:
            s.execute(text("BEGIN IMMEDIATE"))
            col_ids = self._upsert_collections(s, collections)
            if collection_key is not None and collection_key not in col_ids:
                raise ValueError(f"Zotero 中没有分类 {collection_key}")
            scope = _descendants(collections, collection_key) if collection_key else None
            for batch in _batches(resolved):
                self._write_sync_batch(s, batch, col_ids, hashes, live_attachments, result)

            # 增量读取的现存 key 同时包含条目和附件。按主键成批更新，避免大库超过参数上限。
            alive = seen if full else (live_keys or set()) | seen
            stale = [
                id_
                for id_, key in s.execute(
                    select(ItemRow.id, ItemRow.zotero_key).where(
                        ItemRow.zotero_key.is_not(None), ItemRow.status == "active"
                    )
                )
                if key not in alive
            ]
            for ids in _batches(stale):
                s.execute(update(ItemRow).where(ItemRow.id.in_(ids)).values(status="archived"))
            result.archived = len(stale)
            if not full:
                result.removed_files += self._remove_stale_attachments(s, alive)

            # 增量未返回的条目也可能在本次范围内，仍需为它们补排解析任务。
            eligible = (
                select(AttachmentRow.doc_id)
                .join(ItemRow, ItemRow.id == AttachmentRow.item_id)
                .where(
                    ItemRow.zotero_key.is_not(None),
                    ItemRow.status == "active",
                    AttachmentRow.doc_id.is_not(None),
                )
            )
            # 同一文档可由多个附件指向，用任意仍可读的副本解析。
            candidates = self._parse_candidates()
            if scope is None:
                jobs = self._insert_parse_jobs(
                    s, s.execute(candidates.where(AttachmentRow.doc_id.in_(eligible)))
                )
            else:
                scoped = eligible.join(ItemCollectionRow, ItemCollectionRow.item_id == ItemRow.id)
                paths = []
                for ids in _batches([col_ids[k] for k in scope]):
                    doc_ids = scoped.where(ItemCollectionRow.collection_id.in_(ids))
                    paths.extend(s.execute(candidates.where(AttachmentRow.doc_id.in_(doc_ids))))
                jobs = self._insert_parse_jobs(s, paths)

            state = s.get(SyncStateRow, source)
            if state is None:
                state = SyncStateRow(source=source)
                s.add(state)
            now = utcnow()
            state.last_version = library_version
            state.last_synced_at = now
            if full:
                state.last_full_sync_at = now
        self._jobs.publish_enqueued(jobs)
        result.parse_jobs = [job.id for job in jobs]
        return result

    @staticmethod
    def _upsert_collections(s: Session, collections: list[Collection]) -> dict[str, str]:
        existing = {
            r.zotero_key: r
            for r in s.scalars(select(CollectionRow).where(CollectionRow.zotero_key.is_not(None)))
        }
        rows = {}
        for c in collections:
            row = existing.pop(c.key, None)
            if row is None:
                row = CollectionRow(id=new_ulid(), zotero_key=c.key)
                s.add(row)
            row.name = c.name
            rows[c.key] = row
        # 新分类先落库，再设父键，兼容 Zotero 返回子分类在前的顺序。
        s.flush()
        ids = {key: row.id for key, row in rows.items()}
        for c in collections:
            rows[c.key].parent_id = ids.get(c.parent_key or "")
        for row in existing.values():
            s.delete(row)
        s.flush()
        return ids

    def _write_sync_batch(
        self,
        s: Session,
        batch: list[_ResolvedItem],
        col_ids: dict[str, str],
        hashes: dict[str, str],
        live_attachments: set[str],
        result: SyncResult,
    ) -> None:
        keys = [r.item.key for r in batch]
        items = {
            row.zotero_key: row
            for row in s.scalars(select(ItemRow).where(ItemRow.zotero_key.in_(keys)))
        }
        links, tags, pdfs = [], [], {}
        for resolved in batch:
            item = resolved.item
            row = items.get(item.key)
            if row is None:
                row = ItemRow(id=new_ulid(), zotero_key=item.key, zotero_library_id="local")
                s.add(row)
                items[item.key] = row
                result.added += 1
            elif row.zotero_version != item.version or row.status != "active":
                result.updated += 1
            _fill_item(row, item)
            links.extend(
                {"item_id": row.id, "collection_id": col_ids[key]}
                for key in dict.fromkeys(item.collection_keys)
                if key in col_ids
            )
            tags.extend({"item_id": row.id, "tag": tag} for tag in dict.fromkeys(item.tags))
            pdfs.update((key, (row.id, path)) for key, path in resolved.pdfs)
        s.flush()
        item_ids = [row.id for row in items.values()]
        s.execute(delete(ItemCollectionRow).where(ItemCollectionRow.item_id.in_(item_ids)))
        s.execute(delete(ItemTagRow).where(ItemTagRow.item_id.in_(item_ids)))
        if links:
            s.execute(insert(ItemCollectionRow), links)
        if tags:
            s.execute(insert(ItemTagRow), tags)

        attached = {
            row.zotero_key: row
            for keys in _batches(list(pdfs))
            for row in s.scalars(select(AttachmentRow).where(AttachmentRow.zotero_key.in_(keys)))
        }
        self._ensure_documents(s, {doc_id_for(hashes[key]): hashes[key] for key in pdfs})
        for key, (item_id, path) in pdfs.items():
            row = attached.get(key)
            if row is None:
                row = AttachmentRow(zotero_key=key)
                s.add(row)
            row.sha256 = hashes[key]
            row.item_id = item_id
            row.path = str(path)
            row.content_type = "application/pdf"
            row.doc_id = doc_id_for(hashes[key])
        s.flush()
        result.removed_files += self._remove_stale_attachments(s, live_attachments, item_ids)

    @staticmethod
    def _remove_stale_attachments(
        s: Session, alive: set[str], item_ids: list[str] | None = None
    ) -> int:
        query = select(AttachmentRow.id, AttachmentRow.zotero_key)
        if item_ids is None:
            query = query.where(AttachmentRow.zotero_key.is_not(None))
        else:
            query = query.where(AttachmentRow.item_id.in_(item_ids))
        stale = [id_ for id_, key in s.execute(query) if key is not None and key not in alive]
        for ids in _batches(stale):
            s.execute(delete(AttachmentRow).where(AttachmentRow.id.in_(ids)))
        return len(stale)

    def _hash_attachments(self, resolved: list[_ResolvedItem]) -> dict[str, str]:
        """在写事务之外计算 sha256。路径没变就沿用上次的哈希，避免每次同步都重读 PDF。"""
        pdfs = {key: path for r in resolved for key, path in r.pdfs}
        with self._sessions() as s:
            known = {
                key: (path, digest)
                for keys in _batches(list(pdfs))
                for key, path, digest in s.execute(
                    select(
                        AttachmentRow.zotero_key, AttachmentRow.path, AttachmentRow.sha256
                    ).where(AttachmentRow.zotero_key.in_(keys))
                )
            }
        hashes = {}
        for key, path in pdfs.items():
            old_path, old_sha = known.get(key, (None, None))
            hashes[key] = old_sha if old_sha and old_path == str(path) else sha256_file(path)
        return hashes

    @staticmethod
    def _ensure_documents(s: Session, hashes: dict[str, str]) -> None:
        for ids in _batches(list(hashes)):
            existing = set(s.scalars(select(DocumentRow.doc_id).where(DocumentRow.doc_id.in_(ids))))
            s.add_all(
                DocumentRow(doc_id=doc_id, pdf_sha256=hashes[doc_id])
                for doc_id in ids
                if doc_id not in existing
            )
        s.flush()

    @staticmethod
    def _parse_candidates():
        return (
            select(AttachmentRow.doc_id, AttachmentRow.path)
            .join(DocumentRow, DocumentRow.doc_id == AttachmentRow.doc_id)
            .where(DocumentRow.parse_status.in_(["pending", "failed"]))
        )

    def _insert_parse_jobs(
        self, s: Session, candidates: Iterable[Row[tuple[str | None, str]]]
    ) -> list[JobOut]:
        """为有本地 PDF 且没有进行中任务的待解析文档入队。"""
        paths = list(candidates)
        if not paths:
            return []
        active = set(
            s.scalars(
                select(JobRow.payload["doc_id"].as_string()).where(
                    JobRow.kind == "parse",
                    JobRow.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]),
                )
            )
        )
        needs = {
            doc_id
            for doc_id, path in paths
            if doc_id is not None and doc_id not in active and Path(path).is_file()
        }
        return self._jobs.insert_many(s, "parse", [{"doc_id": doc_id} for doc_id in sorted(needs)])

    # ------------------------------------------------------------ 手动导入

    def import_file(self, src: Path) -> tuple[str, bool]:
        """导入本地 PDF，返回 (item_id, 是否新建)。同一 PDF 已手动导入过时直接返回原条目。"""
        result = self.import_files([src])[0]
        if isinstance(result, InvalidImportError):
            raise result
        return result

    def import_files(self, paths: list[Path]) -> list[tuple[str, bool] | InvalidImportError]:
        """按输入顺序返回条目或文件错误。读取并行，元数据读取与写库分批进行。"""
        results = []
        with TemporaryDirectory(dir=self._paths.documents, prefix=".import-") as tmp:
            for start in range(0, len(paths), IMPORT_WRITE_SIZE):
                batch = paths[start : start + IMPORT_WRITE_SIZE]
                staged = list(
                    _import_readers.map(
                        _stage_pdf, batch, (Path(tmp) / str(start + i) for i in range(len(batch)))
                    )
                )
                results.extend(self._write_import_batch(staged))
        return results

    def _write_import_batch(
        self, staged: list[_StagedPdf | InvalidImportError]
    ) -> list[tuple[str, bool] | InvalidImportError]:
        files = {doc_id_for(pdf.sha256): pdf for pdf in staged if isinstance(pdf, _StagedPdf)}
        if not files:
            return [error for error in staged if isinstance(error, InvalidImportError)]

        stmt = (
            select(AttachmentRow.doc_id, ItemRow)
            .join(ItemRow, ItemRow.id == AttachmentRow.item_id)
            .where(AttachmentRow.doc_id.in_(files), ItemRow.zotero_key.is_(None))
            .order_by(AttachmentRow.id.desc())
        )
        # PDF 元数据读取在写事务外，避免等 PyMuPDF 时持有数据库写锁。
        with self._sessions() as s:
            existing_ids = {doc_id for doc_id, _ in s.execute(stmt)}
        titles = {
            doc_id: _pdf_title(pdf.copy)
            for doc_id, pdf in files.items()
            if doc_id not in existing_ids
        }

        results = []
        with self._sessions.begin() as s:
            # 在查重之前取得写锁，让并发请求能看到先提交的条目和任务。
            s.execute(text("BEGIN IMMEDIATE"))
            existing = {doc_id: item for doc_id, item in s.execute(stmt)}
            new_attachments = []
            affected = {}
            for pdf in staged:
                if isinstance(pdf, InvalidImportError):
                    results.append(pdf)
                    continue
                doc_id = doc_id_for(pdf.sha256)
                dest = self._paths.document_dir(doc_id) / "source.pdf"
                try:
                    if not dest.is_file():
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        pdf.copy.replace(dest)
                    else:
                        pdf.copy.unlink()
                except OSError as exc:
                    results.append(InvalidImportError(f"无法保存 {pdf.source.name}：{exc}"))
                    continue

                item = existing.get(doc_id)
                if item is None:
                    title = titles.get(doc_id)
                    item = ItemRow(
                        id=new_ulid(),
                        item_type="document",
                        title=title or pdf.source.stem,
                        extra={
                            "imported_from": str(pdf.source),
                            "title_source": "pdf_meta" if title else "filename",
                        },
                        status="active",
                    )
                    s.add(item)
                    existing[doc_id] = item
                    new_attachments.append(
                        AttachmentRow(
                            item_id=item.id, path=str(dest), sha256=pdf.sha256, doc_id=doc_id
                        )
                    )
                    results.append((item.id, True))
                else:
                    results.append((item.id, item.status != "active"))
                    item.status = "active"
                affected[doc_id] = pdf.sha256

            self._ensure_documents(s, affected)
            s.add_all(new_attachments)
            candidates = self._parse_candidates().where(AttachmentRow.doc_id.in_(affected))
            jobs = self._insert_parse_jobs(s, s.execute(candidates))
        self._jobs.publish_enqueued(jobs)
        return results

    def archive_item(self, item_id: str) -> bool:
        """从文献库移除条目：标记 archived，不删除文件与解析结果。
        Zotero 条目下次同步时会恢复为 active（要彻底删除需在 Zotero 里删）。"""
        with self._sessions.begin() as s:
            row = s.get(ItemRow, item_id)
            if row is None:
                return False
            row.status = "archived"
            return True

    # ------------------------------------------------------------ 查询

    def list_collections(self) -> list[CollectionOut]:
        with self._sessions() as s:
            counts = dict(
                s.execute(
                    select(ItemCollectionRow.collection_id, func.count())
                    .join(ItemRow, ItemRow.id == ItemCollectionRow.item_id)
                    .where(ItemRow.status == "active")
                    .group_by(ItemCollectionRow.collection_id)
                ).all()
            )
            rows = s.scalars(select(CollectionRow).order_by(CollectionRow.name)).all()
            return [
                CollectionOut(
                    id=r.id,
                    zotero_key=r.zotero_key,
                    name=r.name,
                    parent_id=r.parent_id,
                    item_count=counts.get(r.id, 0),
                )
                for r in rows
            ]

    def list_items(
        self,
        collection_id: str | None = None,
        q: str | None = None,
        status: str = "active",
        sort: ItemSort = "added",
        offset: int = 0,
        limit: int = 50,
    ) -> ItemPage:
        query = select(ItemRow).where(ItemRow.status == status)
        if collection_id:
            query = query.join(ItemCollectionRow, ItemCollectionRow.item_id == ItemRow.id).where(
                ItemCollectionRow.collection_id == collection_id
            )
        if q:
            escaped = json.dumps(q)[1:-1]
            if len(q) >= 3 and "\0" not in q:
                candidates = " OR ".join(
                    '"' + term.replace('"', '""') + '"' for term in dict.fromkeys((q, escaped))
                )
                query = query.where(
                    text(
                        "items.rowid IN (SELECT rowid FROM items_fts WHERE items_fts MATCH :terms)"
                    ).bindparams(terms=candidates)
                )
            pattern = f"%{_escape_like(q)}%"
            # authors 列按 JSON 存储，非 ASCII 字符被转义成 \uXXXX，所以作者要用转义后的写法再匹配一次
            json_pattern = f"%{_escape_like(escaped)}%"
            authors = func.cast(ItemRow.authors, String)
            query = query.where(
                ItemRow.title.ilike(pattern, escape="\\")
                | authors.ilike(pattern, escape="\\")
                | authors.ilike(json_pattern, escape="\\")
            )
        order = {
            "added": (ItemRow.created_at.desc(), ItemRow.id.desc()),
            "title": (ItemRow.title, ItemRow.id),
            "year": (ItemRow.year.desc().nulls_last(), ItemRow.title),
        }[sort]
        with self._sessions() as s:
            total = s.scalar(select(func.count()).select_from(query.subquery()))
            rows = s.scalars(query.order_by(*order).offset(offset).limit(limit)).all()
            docs = self._doc_refs(s, [r.id for r in rows])
            items = [_item_out(ItemOut, r, docs.get(r.id, [])) for r in rows]
        return ItemPage(items=items, total=total)

    def get_item(self, item_id: str) -> ItemDetail | None:
        return self.get_items([item_id]).get(item_id)

    def get_items(self, item_ids: list[str]) -> dict[str, ItemDetail]:
        if not item_ids:
            return {}
        with self._sessions() as s:
            docs = self._doc_refs(s, item_ids)
            items = {}
            for row in s.scalars(select(ItemRow).where(ItemRow.id.in_(item_ids))):
                detail = _item_out(ItemDetail, row, docs.get(row.id, []))
                detail.abstract = row.abstract
                detail.extra = row.extra
                items[row.id] = detail
            for id_, tag in s.execute(
                select(ItemTagRow.item_id, ItemTagRow.tag)
                .where(ItemTagRow.item_id.in_(items))
                .order_by(ItemTagRow.tag)
            ):
                items[id_].tags.append(tag)
            for id_, col in s.execute(
                select(ItemCollectionRow.item_id, ItemCollectionRow.collection_id).where(
                    ItemCollectionRow.item_id.in_(items)
                )
            ):
                items[id_].collection_ids.append(col)
            return items

    @staticmethod
    def _doc_refs(s: Session, item_ids: list[str]) -> dict[str, list[DocRef]]:
        if not item_ids:
            return {}
        rows = s.execute(
            select(AttachmentRow, DocumentRow.parse_status)
            .outerjoin(DocumentRow, DocumentRow.doc_id == AttachmentRow.doc_id)
            .where(AttachmentRow.item_id.in_(item_ids))
            .order_by(AttachmentRow.id)
        ).all()
        out: dict[str, list[DocRef]] = {}
        for att, parse_status in rows:
            out.setdefault(att.item_id, []).append(
                DocRef(
                    attachment_id=att.id,
                    doc_id=att.doc_id,
                    filename=Path(att.path).name,
                    parse_status=parse_status,
                    file_exists=Path(att.path).is_file(),
                )
            )
        return out


def _item_out(cls: type[ItemOut], row: ItemRow, docs: list[DocRef]) -> ItemOut:
    return cls(
        id=row.id,
        zotero_key=row.zotero_key,
        item_type=row.item_type,
        title=row.title,
        authors=row.authors,
        year=row.year,
        venue=row.venue,
        doi=row.doi,
        status=row.status,
        created_at=row.created_at,
        documents=docs,
    )


def _escape_like(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _fill_item(row: ItemRow, item: Item) -> None:
    row.zotero_version = item.version
    row.item_type = item.item_type
    row.title = item.title
    row.authors = authors_from_creators(item.creators)
    row.year = item.year
    row.doi = item.doi
    row.venue = item.venue
    row.abstract = item.abstract
    row.extra = {k: v for k, v in item.extra.items() if v is not None}
    row.status = "active"


def _descendants(collections: list[Collection], root: str) -> set[str]:
    children: dict[str, list[str]] = {}
    for c in collections:
        if c.parent_key:
            children.setdefault(c.parent_key, []).append(c.key)
    out, stack = set(), [root]
    while stack:
        key = stack.pop()
        if key not in out:
            out.add(key)
            stack.extend(children.get(key, []))
    return out


def _pdf_title(path: Path) -> str | None:
    try:
        import pymupdf

        with PYMUPDF_LOCK, pymupdf.open(path) as doc:
            title = (doc.metadata or {}).get("title", "").strip()
    except Exception:  # 读不到标题（坏文件、PyMuPDF 加载失败）不影响导入，用文件名
        log.warning("cannot read PDF title from %s", path, exc_info=True)
        return None
    # 很多 PDF 的元数据标题是 "Microsoft Word - xxx.docx" 之类，太短或像文件名的不用
    if len(title) < 8 or title.lower().endswith((".doc", ".docx", ".tex", ".dvi", ".pdf")):
        return None
    return title
