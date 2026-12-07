"""通过 Core API 测量 PDF / Zotero 导入到 IR 和全文索引提交的时间。

先安装 Core 的 dev、eval 依赖。从仓库根目录运行。对比旧版本时，将 PYTHONPATH 指向
旧版 core/ 并加入 --legacy-api。大库预填 16 万条可搜索的 FTS 记录。
"""

import argparse
import asyncio
import hashlib
import json
import os
import statistics
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import perf_counter

import httpx
import psutil
import pymupdf
from sqlalchemy import text

from freeread.domain.ir.models import Document, validate_document
from freeread.infra.parsers import pymupdf_fast
from freeread.infra.search import fts
from freeread.infra.zotero.base import Attachment, Collection, Item
from freeread.main import create_app
from freeread.services import library, parse


class ZoteroFixture:
    def __init__(self, files: list[Path]) -> None:
        self.files = {str(i): path for i, path in enumerate(files)}

    async def list_collections(self):
        return [Collection("papers", "Papers")]

    async def list_items(self, since=None):
        return [
            Item(
                key=f"item-{key}",
                version=1,
                item_type="journalArticle",
                title=path.stem,
                collection_keys=["papers"],
                tags=["benchmark"],
                attachments=[Attachment(key, "application/pdf")],
            )
            for key, path in self.files.items()
        ]

    async def resolve_attachment(self, item, attachment):
        return self.files[attachment.key]


def make_pdfs(root: Path, n: int, mixed: bool) -> list[Path]:
    files = []
    with pymupdf.open() as image_doc:
        page = image_doc.new_page(width=200, height=100)
        page.draw_rect(page.rect, color=(0.3, 0.2, 0.8), fill=(0.8, 0.8, 0.9))
        page.insert_text((20, 52), "Scanned chart", fontsize=14)
        image = page.get_pixmap().tobytes("png")
    for i in range(n):
        path = root / f"paper-{i:03d}.pdf"
        with pymupdf.open() as pdf:
            pdf.set_metadata({"title": f"Benchmark article {i:03d}"})
            pages = 18 if mixed and i % 10 == 0 else 2
            for j in range(pages):
                page = pdf.new_page()
                if mixed and i % 10 == 1:
                    page.insert_image(page.rect, stream=image)
                    continue
                page.insert_text((60, 64), f"Benchmark article {i:03d}", fontsize=19)
                for k in range(8):
                    y = 110 + k * 34
                    page.insert_text((60, y), f"Calibration and retrieval {i}-{j}-{k}")
                    if mixed:
                        page.insert_text((326, y), f"Right column and evidence {i}-{j}-{k}")
                if mixed:
                    page.insert_image(pymupdf.Rect(60, 425, 260, 525), stream=image)
                    grid = pymupdf.Rect(326, 425, 526, 525)
                    page.draw_rect(grid)
                    page.draw_line((426, 425), (426, 525))
                    page.draw_line((326, 475), (526, 475))
                    page.insert_text((335, 447), "Control")
                    page.insert_text((435, 447), "Treatment")
                    page.insert_text((335, 497), "0.51")
                    page.insert_text((435, 497), "0.82")
            pdf.save(path, no_new_id=True)
        files.append(path)
    return files


def prefill(ctx, rows: int) -> None:
    with ctx.sessions.begin() as s:
        existing = s.execute(
            text("SELECT 1 FROM sqlite_master WHERE name = 'blocks_fts_source'")
        ).scalar()
        table = "blocks_fts_source" if existing else "blocks_fts"
        if rows:
            s.execute(
                text(f"""
                    WITH RECURSIVE seq(i) AS (VALUES (1) UNION ALL SELECT i+1 FROM seq WHERE i < :n)
                    INSERT INTO {table}(text, doc_id, block_id)
                    SELECT 'Historical research and searchable data ' || i, 'old_' || (i / 30),
                        'b_' || (i % 30) FROM seq
                """),
                {"n": rows},
            )


def check_results(ctx, doc_ids: set[str]) -> str:
    digest = hashlib.sha256()
    with ctx.sessions() as s:
        for doc_id in sorted(doc_ids):
            doc = Document.model_validate_json(ctx.parse.ir_path(doc_id).read_bytes())
            assert not validate_document(doc)
            blocks = (
                s.execute(
                    text("SELECT block_id FROM blocks WHERE doc_id = :d ORDER BY ord"),
                    {"d": doc_id},
                )
                .scalars()
                .all()
            )
            assert blocks == [b.id for b in doc.blocks]
            for asset in doc.assets:
                assert (ctx.paths.document_dir(doc_id) / asset.path).is_file()
            for query in ("calibration", "ca"):
                hits = fts.search(s, query, doc_id)
                assert all(hit.block_id in blocks for hit in hits)
                assert bool(hits) == any("Calibration" in b.text for b in doc.blocks)
                digest.update(repr(hits).encode())
            digest.update(
                doc.model_dump_json(exclude_none=True, exclude={"parser": {"created_at"}}).encode()
            )
            for asset in doc.assets:
                digest.update((ctx.paths.document_dir(doc_id) / asset.path).read_bytes())
    return digest.hexdigest()


async def check_mixed_resources(ctx, api: httpx.AsyncClient, files: list[Path]) -> str:
    first = library.doc_id_for(library.sha256_file(files[0]))
    digest = hashlib.sha256()
    for x0, y0, x1, y1 in ((60, 425, 260, 525), (326, 425, 526, 525)):
        crop = await api.get(
            f"/documents/{first}/figure-crop",
            params={"page": 0, "x0": x0, "y0": y0, "x1": x1, "y1": y1},
        )
        crop.raise_for_status()
        assert crop.headers["content-type"] == "image/png"
        digest.update(crop.content)
    for path in files[1::10]:
        doc_id = library.doc_id_for(library.sha256_file(path))
        scan = Document.model_validate_json(ctx.parse.ir_path(doc_id).read_bytes())
        assert scan.source.page_count == 2
        assert not any(block.text.strip() for block in scan.blocks)
    return digest.hexdigest()


async def measure(args, files: list[Path], root: Path, mode: str, size: int):
    app = create_app(token=None, data_dir=root)
    ctx = app.state.ctx
    if mode == "zotero":
        ctx.library.connector_factory = lambda: ZoteroFixture(files)
    prefill(ctx, size)
    expected = {library.doc_id_for(library.sha256_file(path)) for path in files}
    count = Counter()
    lock = Lock()
    process = psutil.Process()
    peak = process.memory_info().rss
    # 各阶段记录调用总耗时，包含线程间重叠。端到端用单独的单调时钟。
    hooks = [
        (pymupdf_fast, "extract", "extract"),
        (parse, "_normalize", "normalize"),
        (parse, "_render_assets", "assets"),
        (parse.ParseService, "_store", "store"),
        (fts, "replace_doc", "fts"),
        (library.LibraryService, "_apply_sync", "zotero_write"),
    ]

    def timed(fn, label):
        def wrapper(*a, **kw):
            start = perf_counter()
            try:
                return fn(*a, **kw)
            finally:
                with lock:
                    count[label] += perf_counter() - start

        return wrapper

    original = [(obj, name, getattr(obj, name)) for obj, name, _ in hooks]
    for (obj, name, fn), (_, _, label) in zip(original, hooks, strict=True):
        setattr(obj, name, timed(fn, label))

    async def sample_rss():
        nonlocal peak
        while True:
            peak = max(peak, process.memory_info().rss)
            await asyncio.sleep(0.01)

    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as api,
            ctx.bus.subscribe() as sub,
            asyncio.timeout(180),
        ):
            sampler = asyncio.create_task(sample_rss())
            try:
                start = perf_counter()
                if mode == "zotero":
                    response = await api.post("/library/sync", json={})
                    response.raise_for_status()
                elif args.legacy_api:
                    for path in files:
                        response = await api.post("/library/import-file", json={"path": str(path)})
                        response.raise_for_status()
                else:
                    response = await api.post(
                        "/library/import-files",
                        json={"paths": [str(path) for path in files]},
                    )
                    response.raise_for_status()
                    assert all("item" in result for result in response.json())
                ingress = perf_counter() - start
                ready = set()
                sync_job = response.json()["id"] if mode == "zotero" else None
                synced = sync_job is None
                while ready != expected or not synced:
                    event = await sub.get()
                    if event.type == "job" and event.data["status"] == "failed":
                        raise RuntimeError(event.data["error"])
                    if event.type == "job" and event.data["id"] == sync_job:
                        synced = event.data["status"] == "done"
                    if event.type == "document" and event.data["parse_status"] == "ready":
                        ready.add(event.data["doc_id"])
                elapsed = perf_counter() - start
                times = dict(count)
            finally:
                sampler.cancel()
                await asyncio.gather(sampler, return_exceptions=True)
            signature = check_results(ctx, expected)
            if args.mixed:
                resources = await check_mixed_resources(ctx, api, files)
                signature = hashlib.sha256((signature + resources).encode()).hexdigest()
    finally:
        for obj, name, fn in original:
            setattr(obj, name, fn)
    return {
        "elapsed_s": elapsed,
        "request_s": ingress,
        "peak_mib": peak / 2**20,
        **times,
        "signature": signature,
    }


async def run(args):
    with TemporaryDirectory(prefix="freeread-ingest-") as tmp:
        root = Path(tmp)
        for engine in ("MINERU", "DOCLING", "MARKER"):
            os.environ[f"FREEREAD_{engine}_PYTHON"] = str(root / "no-engine")
        files = make_pdfs(root, args.count, args.mixed)
        for mode in (args.mode,) if args.mode else ("pdf", "zotero"):
            for size in (0, 160_000):
                samples = []
                for i in range(args.runs):
                    with TemporaryDirectory(dir=root) as db:
                        sample = await measure(args, files, Path(db), mode, size)
                    samples.append(sample)
                    print(
                        json.dumps({"mode": mode, "prefill": size, "run": i + 1, **sample}),
                        flush=True,
                    )
                summary = {
                    key: statistics.median(sample[key] for sample in samples)
                    for key in samples[0]
                    if key != "signature"
                }
                print(
                    json.dumps(
                        {
                            "mode": mode,
                            "prefill": size,
                            "median": summary,
                            "slowest_s": max(x["elapsed_s"] for x in samples),
                            "max_peak_mib": max(x["peak_mib"] for x in samples),
                        }
                    ),
                    flush=True,
                )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy-api", action="store_true")
    parser.add_argument("--mixed", action="store_true")
    parser.add_argument("--mode", choices=("pdf", "zotero"))
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--count", type=int, choices=range(1, 101), default=100, metavar="1..100")
    asyncio.run(run(parser.parse_args()))
