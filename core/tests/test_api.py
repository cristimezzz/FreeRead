import asyncio

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel
from starlette.requests import ClientDisconnect

from freeread.api.sse import bus_stream, model_sse_response
from freeread.infra.jobs.events import EventBus
from freeread.infra.llm.errors import LLMError
from freeread.main import create_app
from freeread.services.llm_preflight import PreflightError
from tests.conftest import AUTH

PROVIDER = {"id": "deepseek", "name": "DeepSeek", "base_url": "https://api.deepseek.com/v1"}


def test_settings_defaults(client):
    s = client.get("/settings").json()
    assert s["target_lang"] == "zh-CN"
    assert s["parse_engine"] == "auto"
    assert s["parse_device"] == "auto"
    assert s["local_parse_concurrency"] == 1
    assert s["mineru_api_concurrency"] == 8
    assert s["appearance"]["theme_mode"] == "system"
    assert s["appearance"]["seed_color"] == "#D97757"
    assert s["appearance"]["style"] == "native"
    assert s["appearance"]["follow_system_accent"] is True
    assert s["providers"] == [] and s["routes"] == {}


def test_settings_roundtrip_persists(client, tmp_path):
    s = client.get("/settings").json()
    s["appearance"]["seed_color"] = "#00639b"
    s["local_parse_concurrency"] = 3
    s["mineru_api_concurrency"] = 16
    s["providers"] = [PROVIDER]
    s["routes"] = {"translate": {"provider_id": "deepseek", "model": "deepseek-chat"}}
    resp = client.put("/settings", json=s)
    assert resp.status_code == 200, resp.text
    assert resp.json()["appearance"]["seed_color"] == "#00639B"

    # 新进程（同一数据目录）读到同样的设置
    with TestClient(create_app(token="secret", data_dir=tmp_path / "data"), headers=AUTH) as c2:
        s2 = c2.get("/settings").json()
    assert s2["providers"][0]["kind"] == "openai_compatible"
    assert s2["routes"]["translate"]["model"] == "deepseek-chat"
    assert s2["local_parse_concurrency"] == 3
    assert s2["mineru_api_concurrency"] == 16


def test_settings_validation(client):
    s = client.get("/settings").json()
    bad_route = s | {"routes": {"translate": {"provider_id": "nope", "model": "m"}}}
    assert client.put("/settings", json=bad_route).status_code == 422
    # 密钥不允许进设置
    with_key = s | {"providers": [PROVIDER | {"api_key": "sk-xxx"}]}
    assert client.put("/settings", json=with_key).status_code == 422
    # M3 时期的默认紫色换成新的默认强调色（ADR-0007）
    legacy = s | {"appearance": s["appearance"] | {"seed_color": "#6750a4"}}
    assert client.put("/settings", json=legacy).json()["appearance"]["seed_color"] == "#D97757"
    bad_color = s | {"appearance": s["appearance"] | {"seed_color": "red"}}
    assert client.put("/settings", json=bad_color).status_code == 422
    bad_style = s | {"appearance": s["appearance"] | {"style": "gtk"}}
    assert client.put("/settings", json=bad_style).status_code == 422
    assert client.put("/settings", json=s | {"parse_device": "tpu"}).status_code == 422
    assert client.put("/settings", json=s | {"parse_device": "gpu"}).json()["parse_device"] == "gpu"
    for field in ("local_parse_concurrency", "mineru_api_concurrency"):
        for value in (0, 33, 1.5, True, "8"):
            assert client.put("/settings", json=s | {field: value}).status_code == 422


def test_settings_invalid_stored_value_falls_back_to_default(client):
    ctx = client.app.state.ctx
    from freeread.infra.db.models import SettingRow

    with ctx.sessions.begin() as s:
        s.merge(SettingRow(key="parse_engine", value="removed_engine"))
        s.merge(SettingRow(key="target_lang", value="en"))
    s = client.get("/settings").json()
    assert s["parse_engine"] == "auto" and s["target_lang"] == "en"


def test_onboarding_flag(client):
    ctx = client.app.state.ctx
    from freeread.infra.db.models import SettingRow

    # 全新安装：显示欢迎向导
    s = client.get("/settings").json()
    assert s["onboarding_done"] is False
    # 显式存过 False（重新打开向导）仍为 False
    assert client.put("/settings", json=s).json()["onboarding_done"] is False
    assert client.get("/settings").json()["onboarding_done"] is False
    # 向导出现之前的老用户：有别的设置行、没有这一项
    with ctx.sessions.begin() as db:
        db.delete(db.get(SettingRow, "onboarding_done"))
    assert client.get("/settings").json()["onboarding_done"] is True


def test_onboarding_flag_ignores_non_settings_rows(client):
    ctx = client.app.state.ctx
    from freeread.infra.db.models import SettingRow

    with ctx.sessions.begin() as db:
        db.merge(SettingRow(key="not_an_app_setting", value={"x": 1}))
    assert client.get("/settings").json()["onboarding_done"] is False


def test_jobs_api(client):
    ctx = client.app.state.ctx
    job = ctx.jobs.enqueue("no_handler_yet", {"doc_id": "d_1"})

    listed = client.get("/jobs", params={"status": "queued"}).json()
    assert [j["id"] for j in listed] == [job.id]
    assert client.get(f"/jobs/{job.id}").json()["payload"] == {"doc_id": "d_1"}
    assert client.get("/jobs/missing").status_code == 404

    cancelled = client.post(f"/jobs/{job.id}/cancel").json()
    assert cancelled["status"] == "cancelled"
    assert client.get("/jobs", params={"status": "queued"}).json() == []


async def test_bus_stream_formats_sse():
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    disconnected = False

    async def is_disconnected():
        return disconnected

    stream = bus_stream(bus, {"job"}, is_disconnected, heartbeat=0.05)
    assert await anext(stream) == "event: ready\ndata: {}\n\n"
    bus.publish("translation", {"ignored": True})
    bus.publish("job", {"id": "j1", "message": "解析中"})
    assert await anext(stream) == 'event: job\ndata: {"id": "j1", "message": "解析中"}\n\n'
    assert await anext(stream) == ": ping\n\n"
    disconnected = True
    assert [chunk async for chunk in stream] == []
    assert bus.subscriber_count == 0


async def test_bus_publish_from_worker_thread():
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    async with bus.subscribe() as sub:
        await asyncio.to_thread(bus.publish, "job", {"id": "x"})
        event = await asyncio.wait_for(sub.get(), 1)
    assert event.data == {"id": "x"}


@pytest.mark.parametrize("failure", ["preflight", "model", "none"])
async def test_model_sse_events(failure):
    class Payload(BaseModel):
        text: str

    async def events():
        if failure == "preflight":
            raise PreflightError("missing_api_key", "缺少密钥", provider_id="test")
        yield "delta", Payload(text="正文")
        if failure == "model":
            raise LLMError("模型错误")

    chunks = [chunk async for chunk in model_sse_response(events(), _connected).body_iterator]
    if failure == "preflight":
        assert chunks[:-1] == [
            (
                'event: error\ndata: {"code": "missing_api_key", "message": "缺少密钥", '
                '"provider_id": "test"}\n\n'
            )
        ]
    else:
        assert chunks[0] == 'event: delta\ndata: {"text": "正文"}\n\n'
        assert chunks[1:-1] == (
            [
                'event: error\ndata: {"code": "llm_error", "message": "模型错误", "provider_id": null}\n\n'
            ]
            if failure == "model"
            else []
        )
    assert chunks[-1] == "event: done\ndata: {}\n\n"


async def _connected():
    return False


@pytest.mark.parametrize("disconnect", ["receive", "send", "cancel"])
async def test_model_sse_closes_service_during_send(disconnect):
    class Payload(BaseModel):
        text: str

    sending = asyncio.Event()
    closed = asyncio.Event()

    async def events():
        try:
            yield "delta", Payload(text="正文")
        finally:
            await asyncio.sleep(0)
            closed.set()

    async def receive():
        await sending.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body":
            assert message["body"].startswith(b"event: delta\n")
            sending.set()
            if disconnect == "send":
                raise OSError("client disconnected")
            await asyncio.Future()

    response = model_sse_response(events(), _connected)
    scope = {"type": "http", "asgi": {"spec_version": "2.3" if disconnect == "receive" else "2.4"}}
    async with asyncio.timeout(1):
        if disconnect == "cancel":
            task = asyncio.create_task(response(scope, receive, send))
            await sending.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif disconnect == "send":
            with pytest.raises(ClientDisconnect):
                await response(scope, receive, send)
        else:
            await response(scope, receive, send)
    assert closed.is_set()


def test_consent_is_revoked_when_provider_base_url_changes_or_is_removed(client):
    s = client.get("/settings").json()
    s["providers"] = [PROVIDER]
    s["consented_providers"] = ["deepseek"]
    assert client.put("/settings", json=s).json()["consented_providers"] == ["deepseek"]

    # 同意是针对某个地址给的；换了地址要重新询问
    s["providers"] = [{**PROVIDER, "base_url": "https://evil.example/v1"}]
    assert client.put("/settings", json=s).json()["consented_providers"] == []

    # 服务被删除后，同意也一并作废
    s["consented_providers"] = ["deepseek"]
    assert client.put("/settings", json=s).json()["consented_providers"] == ["deepseek"]
    s["providers"] = []
    assert client.put("/settings", json=s).json()["consented_providers"] == []
