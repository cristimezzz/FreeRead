import asyncio

import pytest

from freeread.infra.db.models import JobRow
from freeread.infra.jobs.queue import JobStatus
from freeread.infra.jobs.worker import JobContext, JobWorker
from freeread.services.parse import ParseOutcome


async def wait_status(ctx, job_id, *statuses, timeout=5.0):
    async def poll():
        while (job := ctx.jobs.get(job_id)).status not in statuses:
            await asyncio.sleep(0.01)
        return job

    return await asyncio.wait_for(poll(), timeout)


@pytest.fixture
async def worker(ctx):
    ctx.bus.bind_loop(asyncio.get_running_loop())
    w = JobWorker(ctx.jobs, ctx.bus, poll_interval=0.05)
    yield w
    await w.stop()


async def test_job_runs_and_reports_progress(ctx, worker):
    seen = []

    async def handler(job_ctx: JobContext):
        seen.append(job_ctx.job.payload)
        await job_ctx.report(0.5, "half")
        assert ctx.jobs.get(job_ctx.job.id).message == "half"
        job_ctx.completion_message = "finished"

    worker.register("demo", handler)
    await worker.start()
    job = ctx.jobs.enqueue("demo", {"x": 1})
    done = await wait_status(ctx, job.id, JobStatus.DONE)
    assert seen == [{"x": 1}]
    assert done.progress == 1.0 and done.attempts == 1 and done.finished_at
    assert done.message == "finished"


async def test_dependency_chain_runs_in_order(ctx, worker):
    order = []

    async def handler(job_ctx: JobContext):
        await asyncio.sleep(0.02)
        order.append(job_ctx.job.payload["name"])

    worker.register("step", handler, concurrency=4)
    a = ctx.jobs.enqueue("step", {"name": "import"})
    b = ctx.jobs.enqueue("step", {"name": "parse"}, depends_on=a.id)
    c = ctx.jobs.enqueue("step", {"name": "embed"}, depends_on=b.id)
    await worker.start()
    await wait_status(ctx, c.id, JobStatus.DONE)
    assert order == ["import", "parse", "embed"]


async def test_failed_dependency_cancels_dependents(ctx, worker):
    async def boom(job_ctx: JobContext):
        raise ValueError("bad pdf")

    async def ok(job_ctx: JobContext):
        pass

    worker.register("parse", boom)
    worker.register("embed", ok)
    a = ctx.jobs.enqueue("parse")
    b = ctx.jobs.enqueue("embed", depends_on=a.id)
    await worker.start()
    failed = await wait_status(ctx, a.id, JobStatus.FAILED)
    assert failed.error == "ValueError: bad pdf"
    cancelled = await wait_status(ctx, b.id, JobStatus.CANCELLED)
    assert a.id in cancelled.error


async def test_retry_until_max_attempts(ctx, worker):
    calls = 0

    async def flaky(job_ctx: JobContext):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("429")

    worker.register("translate", flaky, max_attempts=2)
    job = ctx.jobs.enqueue("translate")
    await worker.start()
    done = await wait_status(ctx, job.id, JobStatus.DONE)
    assert done.attempts == 2 and done.error is None


async def test_per_kind_concurrency_limit(ctx, worker):
    active = peak = 0

    async def heavy(job_ctx: JobContext):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.05)
        active -= 1

    worker.register("parse", heavy, concurrency=1)
    jobs = [ctx.jobs.enqueue("parse") for _ in range(3)]
    await worker.start()
    for job in jobs:
        await wait_status(ctx, job.id, JobStatus.DONE)
    assert peak == 1


async def test_parse_partitions_have_independent_limits_and_reload_settings(ctx, monkeypatch):
    settings = ctx.settings.get()
    settings.parsers.docling.mode = "api"
    ctx.settings.put(settings)
    release = {
        doc: asyncio.Event() for doc in ["quick", "l0", "l1", "l2", *(f"a{i}" for i in range(9))]
    }

    async def parse(doc_id, engine, progress, force=False, *, partition=None):
        assert partition == {"mineru": "local", "docling": "api:docling", "pymupdf": None}[engine]
        await release[doc_id].wait()
        return ParseOutcome("cached")

    monkeypatch.setattr(ctx.parse, "run", parse)
    local = [
        ctx.jobs.enqueue("parse_hq", {"engine": "mineru", "doc_id": f"l{i}"}) for i in range(3)
    ]
    api = [ctx.jobs.enqueue("parse_hq", {"engine": "docling", "doc_id": f"a{i}"}) for i in range(9)]
    quick = ctx.jobs.enqueue("parse", {"engine": "pymupdf", "doc_id": "quick"})
    ctx.bus.bind_loop(asyncio.get_running_loop())
    await ctx.worker.start()
    try:
        for job in [local[0], *api[:8], quick]:
            await wait_status(ctx, job.id, JobStatus.RUNNING)
        assert ctx.jobs.get(local[1].id).status == JobStatus.QUEUED
        assert ctx.jobs.get(api[8].id).status == JobStatus.QUEUED

        settings.local_parse_concurrency = 2
        ctx.settings.put(settings)
        ctx.worker.wake()
        await wait_status(ctx, local[1].id, JobStatus.RUNNING)
        settings.local_parse_concurrency = 1
        ctx.settings.put(settings)
        release["l0"].set()
        release["a0"].set()
        await wait_status(ctx, api[8].id, JobStatus.RUNNING)
        assert ctx.jobs.get(local[2].id).status == JobStatus.QUEUED
        release["l1"].set()
        await wait_status(ctx, local[2].id, JobStatus.RUNNING)

        for event in release.values():
            event.set()
        for job in [*local, *api, quick]:
            await wait_status(ctx, job.id, JobStatus.DONE)
    finally:
        await ctx.worker.stop()


async def test_mineru_api_limit_reloads_independently_of_docling(ctx, monkeypatch):
    settings = ctx.settings.get()
    settings.parsers.mineru.mode = settings.parsers.docling.mode = "api"
    settings.mineru_api_concurrency = 1
    ctx.settings.put(settings)
    release = {name: asyncio.Event() for name in ("m0", "m1", "m2", "d0")}

    async def parse(doc_id, engine, progress, force=False, *, partition=None):
        assert partition == f"api:{engine}"
        await release[doc_id].wait()
        return ParseOutcome("cached")

    monkeypatch.setattr(ctx.parse, "run", parse)
    jobs = {
        name: ctx.jobs.enqueue(
            "parse_hq", {"engine": "mineru" if name.startswith("m") else "docling", "doc_id": name}
        ).id
        for name in release
    }
    ctx.bus.bind_loop(asyncio.get_running_loop())
    await ctx.worker.start()
    try:
        await wait_status(ctx, jobs["m0"], JobStatus.RUNNING)
        await wait_status(ctx, jobs["d0"], JobStatus.RUNNING)
        assert ctx.jobs.get(jobs["m1"]).status == JobStatus.QUEUED

        settings.mineru_api_concurrency = 2
        ctx.settings.put(settings)
        ctx.worker.wake()
        await wait_status(ctx, jobs["m1"], JobStatus.RUNNING)

        settings.mineru_api_concurrency = 1
        ctx.settings.put(settings)
        release["m0"].set()
        await wait_status(ctx, jobs["m0"], JobStatus.DONE)
        await ctx.worker._fill()
        assert ctx.jobs.get(jobs["m2"]).status == JobStatus.QUEUED
        release["m1"].set()
        await wait_status(ctx, jobs["m2"], JobStatus.RUNNING)
    finally:
        await ctx.worker.stop()


@pytest.mark.parametrize("started_in_api", [False, True])
async def test_parse_job_requeues_if_its_mode_changed_after_claim(ctx, started_in_api):
    job = ctx.jobs.enqueue("parse_hq", {"engine": "mineru", "doc_id": "queued-document"})
    claimed = ctx.jobs.claim_next({"parse_hq"})
    assert claimed is not None
    settings = ctx.settings.get()
    settings.parsers.mineru.mode = "local" if started_in_api else "api"
    ctx.settings.put(settings)

    partition = "api:mineru" if started_in_api else "local"
    await ctx.parse.run_parse_hq_job(JobContext(claimed, ctx.jobs, partition))

    assert ctx.jobs.get(job.id).status == JobStatus.QUEUED


async def test_cancel_running_and_queued(ctx, worker):
    started = asyncio.Event()

    async def forever(job_ctx: JobContext):
        started.set()
        await asyncio.Event().wait()

    worker.register("long", forever)
    running = ctx.jobs.enqueue("long")
    queued = ctx.jobs.enqueue("other")  # 没有 handler，一直排队
    await worker.start()
    await asyncio.wait_for(started.wait(), 5)

    assert (await worker.cancel(running.id)).status == JobStatus.CANCELLED
    assert (await worker.cancel(queued.id)).status == JobStatus.CANCELLED
    assert worker.running_ids == set()


async def test_unregistered_kind_stays_queued(ctx, worker):
    job = ctx.jobs.enqueue("kg_extract")
    await worker.start()
    await asyncio.sleep(0.2)
    assert ctx.jobs.get(job.id).status == JobStatus.QUEUED


async def test_shutdown_requeues_and_restart_resumes(ctx, worker):
    started = asyncio.Event()
    finished = []

    async def slow(job_ctx: JobContext):
        started.set()
        await asyncio.sleep(10)

    worker.register("parse", slow)
    job = ctx.jobs.enqueue("parse")
    await worker.start()
    await asyncio.wait_for(started.wait(), 5)
    await worker.stop()
    assert ctx.jobs.get(job.id).status == JobStatus.QUEUED

    async def fast(job_ctx: JobContext):
        finished.append(job_ctx.job.id)

    w2 = JobWorker(ctx.jobs, ctx.bus, poll_interval=0.05)
    w2.register("parse", fast)
    await w2.start()
    try:
        done = await wait_status(ctx, job.id, JobStatus.DONE)
    finally:
        await w2.stop()
    assert finished == [job.id] and done.attempts == 2


async def test_stop_is_not_swallowed_by_simultaneous_wake(ctx):
    """stop() 的取消与 wake 落在同一轮事件循环时，调度循环也必须退出。

    Python 3.11 的 asyncio.wait_for 在内层 future 恰好完成时会吞掉取消，
    调度循环就会一直转下去，stop() 永远等不到它（CI 上曾因此卡死）。
    """
    w = JobWorker(ctx.jobs, ctx.bus, poll_interval=60)
    await w.start()
    await asyncio.sleep(0.1)  # 调度循环停在等待 wake 上
    w.wake()
    await asyncio.wait_for(w.stop(), 5)


async def test_recover_resets_running_jobs_after_crash(ctx):
    job = ctx.jobs.enqueue("parse")
    with ctx.sessions.begin() as s:
        s.get(JobRow, job.id).status = JobStatus.RUNNING
    assert ctx.jobs.recover() == 1
    assert ctx.jobs.get(job.id).status == JobStatus.QUEUED


async def test_job_events_are_published(ctx, worker):
    async def handler(job_ctx: JobContext):
        await job_ctx.report(0.3)

    worker.register("demo", handler)
    statuses = []
    async with ctx.bus.subscribe() as sub:
        await worker.start()
        job = ctx.jobs.enqueue("demo")
        while True:
            event = await asyncio.wait_for(sub.get(), 5)
            if event.data["id"] == job.id:
                statuses.append((event.data["status"], event.data["progress"]))
                if event.data["status"] == JobStatus.DONE:
                    break
    assert statuses == [("queued", 0.0), ("running", 0.0), ("running", 0.3), ("done", 1.0)]
