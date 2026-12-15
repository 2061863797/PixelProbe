"""持久任务的领取、等待、维护互斥与媒体引用生命周期。"""
import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session

from pixelprobe_mcp import jobs, server
from pixelprobe_mcp.config import ServerConfig
from pixelprobe_mcp.models import ToolEnvelope
from pixelprobe_mcp.service import PixelProbeService
from pixelprobe_mcp.worker import WorkerError


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def manager(tmp_path, monkeypatch):
    instance = jobs.JobManager(ServerConfig((tmp_path,), tmp_path / "artifacts"))
    monkeypatch.setattr(server, "SERVICE", PixelProbeService(instance.config))
    monkeypatch.setattr(server, "_JOB_MANAGER", instance)
    monkeypatch.setattr(server, "_REFS", server._REFS.copy())
    server._REFS.clear()
    monkeypatch.setattr(server, "_ref_count", 0)
    yield instance
    instance.shutdown(wait=True)


def complete(manager, monkeypatch, result, *, persistent=True, media="clip.mkv"):
    monkeypatch.setattr(manager, "_run_with_memory_retry", lambda job: result)
    job = manager.submit("capability", {"media_path": media}, timeout_seconds=5,
                         persistent=persistent)
    returned = job.future.result(5)
    assert job.status == "succeeded"
    if persistent:
        assert returned is job.result is None and job.job_id not in manager._jobs
    return job


def expire(manager, job):
    record = job.public()
    record["finished_at"] = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    manager._write_json(manager._record_path(job.job_id), record)


@pytest.mark.anyio
@pytest.mark.parametrize("value", [{"x": 1}, {}, None, ({"data": {}}, []),
                                   ({"data": {}}, [("frame", b"png")])])
async def test_wait_restores_original_shape_for_multiple_callers(manager, monkeypatch, value):
    job = complete(manager, monkeypatch, value)
    assert await asyncio.gather(*(manager.wait(job) for _ in range(4))) == [value] * 4
    assert job.result is job.future.result() is None
    assert manager.result(job.job_id) == manager.split_result(value)
    fast = complete(manager, monkeypatch, value, persistent=False)
    assert await manager.wait(fast) is value


@pytest.mark.anyio
async def test_claim_reads_metadata_once_even_if_removed_after_read(manager, monkeypatch):
    job = complete(manager, monkeypatch, {"data": {"refs": {"event1": "f=1"}}})
    record = manager._record_path(job.job_id)
    read = Path.open
    reads = []

    def observe(path, *args, **kwargs):
        if path == record:
            reads.append(path)
            if len(reads) > 1:
                raise FileNotFoundError
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", observe)
    result = await server.pixelprobe_job("result", job.job_id)
    assert result.structuredContent["data"]["refs"]["event1"] == "f=1"
    assert reads == [record]
    assert server._refs_for("clip.mkv", {}) == {"event1": "f=1"}


def test_claim_during_maintenance_allows_queries(manager, monkeypatch):
    value = ({"data": {}}, [("frame", b"x" * 1024)])
    job = complete(manager, monkeypatch, value)
    old = complete(manager, monkeypatch, {})
    expire(manager, old)
    barrier = threading.Barrier(4)
    release = threading.Event()
    read = Path.open

    def paused(path, *args, **kwargs):
        if path.name == f"{job.job_id}.0.png":
            barrier.wait(5)
            assert release.wait(5)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", paused)
    with ThreadPoolExecutor(6) as pool:
        claims = [pool.submit(manager.result, job.job_id) for _ in range(3)]
        try:
            barrier.wait(5)
            queries = [pool.submit(manager.get, job.job_id) for _ in range(8)]
            assert all(f.result(2)["result_ready"] for f in queries)
            assert pool.submit(manager.maintain_storage, dry_run=False).result(2)["blocked"]
        finally:
            release.set()
        assert all(f.result(3) == value for f in claims)
    assert manager.maintain_storage(dry_run=False)["removed_jobs"] == 1
    assert manager.result_media(old.job_id) is None


@pytest.mark.anyio
@pytest.mark.parametrize("damage,code", [
    ("bad_json", "MCP_JOB_INVALID"), ("wrong_id", "MCP_JOB_INVALID"),
    ("bad_status", "MCP_JOB_INVALID"), ("expired", "MCP_JOB_EXPIRED"),
    ("missing", "MCP_RESULT_INVALID"), ("bad_result", "MCP_RESULT_INVALID"),
    ("wrong_shape", "MCP_RESULT_INVALID"), ("denied", "MCP_STORAGE_UNAVAILABLE"),
])
async def test_storage_errors_stay_inside_protocol(manager, monkeypatch, damage, code):
    job = complete(manager, monkeypatch, {"data": {}})
    record = manager._record_path(job.job_id)
    result = record.with_suffix(".result.json")
    if damage == "expired":
        expire(manager, job)
    elif damage == "missing":
        result.unlink()
    elif damage == "denied":
        read = Path.open

        def deny(path, *args, **kwargs):
            if path == record:
                raise PermissionError("sensitive")
            return read(path, *args, **kwargs)
        monkeypatch.setattr(Path, "open", deny)
    elif damage == "bad_json":
        record.write_text("{", encoding="utf-8")
    elif damage in {"wrong_id", "bad_status"}:
        data = job.public()
        data["job_id" if damage == "wrong_id" else "status"] = "invalid"
        record.write_text(json.dumps(data), encoding="utf-8")
    else:
        result.write_text("[]" if damage == "bad_result" else '{"images":[]}', encoding="utf-8")
    actions = ["result"] if code == "MCP_RESULT_INVALID" else ["get", "cancel", "result"]
    for action in actions:
        with pytest.raises(ToolError, match=code) as caught:
            await server.pixelprobe_job(action, job.job_id)
        assert "sensitive" not in str(caught.value)
    with pytest.raises(WorkerError, match=code):
        await manager.wait(job)
    if damage == "expired":
        assert manager.maintain_storage(dry_run=False)["removed_jobs"] == 1
        with pytest.raises(ToolError, match="MCP_JOB_EXPIRED"):
            await server.pixelprobe_job("get", job.job_id)


@pytest.mark.anyio
async def test_timeout_one_waiter_does_not_cancel_shared_job(manager, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    save = manager._save_result

    def paused(job):
        entered.set()
        assert release.wait(5)
        save(job)

    monkeypatch.setattr(manager, "_save_result", paused)
    monkeypatch.setattr(manager, "_run_with_memory_retry", lambda job: {"data": {}})
    job = manager.submit("capability", {}, timeout_seconds=5, persistent=True)
    try:
        assert entered.wait(2)
        assert manager.get(job.job_id).status == "running" and not job.result_ready
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(manager.wait(job), timeout=0.05)
        assert not job.cancel_event.is_set()
    finally:
        release.set()
    assert await manager.wait(job) == {"data": {}}


@pytest.mark.anyio
@pytest.mark.parametrize("failure,state", [(TimeoutError(), "timeout"),
                                           (WorkerError("MCP_CANCELLED"), "cancelled"),
                                           (WorkerError("MCP_OPERATION_FAILED：失败"), "failed")])
async def test_wait_terminal_state(manager, monkeypatch, failure, state):
    def fail(job):
        raise failure
    monkeypatch.setattr(manager, "_run_with_memory_retry", fail)
    job = manager.submit("capability", {}, timeout_seconds=5, persistent=True)
    with pytest.raises(WorkerError, match="MCP_"):
        await manager.wait(job)
    assert manager.get(job.job_id)["status"] == state
    with pytest.raises(WorkerError, match=state):
        manager.result(job.job_id)


@pytest.mark.anyio
async def test_claim_after_mcp_reconnect(manager, monkeypatch):
    monkeypatch.setattr(manager, "_run_with_memory_retry", lambda job: {"data": {"x": 9}})
    async with create_connected_server_and_client_session(server.mcp) as client:
        submitted = await client.call_tool("pixelprobe_overview", {"media_path": "x", "wait": False})
        job_id = submitted.structuredContent["data"]["job_id"]
        while (await client.call_tool("pixelprobe_job", {"action": "get", "job_id": job_id})
               ).structuredContent["data"]["status"] in {"queued", "running"}:
            await asyncio.sleep(0.01)
    manager.shutdown(wait=True)
    restarted = jobs.JobManager(manager.config)
    monkeypatch.setattr(server, "_JOB_MANAGER", restarted)
    try:
        async with create_connected_server_and_client_session(server.mcp) as client:
            result = await client.call_tool("pixelprobe_job", {"action": "result", "job_id": job_id})
            assert result.structuredContent["data"] == {"x": 9}
    finally:
        restarted.shutdown(wait=True)


def test_media_limit_expiry_and_snapshot(manager, monkeypatch):
    monkeypatch.setattr(jobs, "MAX_RESULT_MEDIA", 3, raising=False)
    monkeypatch.setattr(server, "_MAX_MEDIA", 3, raising=False)
    tasks = []
    for n in range(3):
        tasks.append(complete(manager, monkeypatch, {}, media=str(n)))
        server._remember_refs(str(n), {"event1": f"f={n}"})
    snapshot = server._refs_for("0", {})
    assert manager.result_media(tasks[0].job_id) == "0"
    complete(manager, monkeypatch, {}, media="3")
    server._remember_refs("3", {"event1": "f=3"})
    assert len(manager._result_media) == len(server._REFS) == 3
    assert server._refs_for("0", {}) == snapshot and not server._refs_for("1", {})
    assert manager.result_media(tasks[1].job_id) is None
    assert manager.result(tasks[1].job_id) == ({}, [])
    now = jobs.time.time()
    monkeypatch.setattr(jobs.time, "time", lambda: now + 8 * 86400)
    assert manager.result_media(tasks[0].job_id) is None
    assert not server._refs_for("0", {})
    assert snapshot == {"event1": "f=0"}
    assert server._refs_for("0", snapshot) == snapshot


def test_many_media_concurrent_registration(manager):
    def register(n):
        server._remember_refs(str(n), {"event1": f"f={n}"})
        value = server._refs_for(str(n), {})
        assert not value or value["event1"] == f"f={n}"
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(register, range(10000)))
    assert len(server._REFS) <= server._MAX_MEDIA


@pytest.mark.anyio
async def test_result_checksum_and_legacy_pair(manager, monkeypatch):
    job = complete(manager, monkeypatch, {"data": {"count": 1}})
    record = manager._record_path(job.job_id)
    result = record.with_suffix(".result.json")
    result.write_text('{"result":{"data":{"count":2}},"images":[]}', encoding="utf-8")
    with pytest.raises(WorkerError, match="MCP_RESULT_INVALID"):
        await manager.wait(job)
    assert manager.get(job.job_id) == job.public()
    manager._write_json(record, job.public())  # 2.1.2 没有结果摘要和 paired 标识
    assert manager.result(job.job_id) == ({"data": {"count": 2}}, [])


@pytest.mark.anyio
async def test_identity_and_explicit_refs_survive_eviction(manager, tmp_path, monkeypatch):
    from pixelprobe.address import parse_address
    from pixelprobe.models.errors import AddressError
    path = tmp_path / "same.png"
    path.write_bytes(b"original")
    original = {"event1": "f=7..9"}
    envelope = ToolEnvelope(data={"refs": original})
    envelope._ref_identity = manager.config.resolve_file_identity(str(path))
    job = complete(manager, monkeypatch, (envelope, []), media=str(path))
    reply = await server.pixelprobe_job("result", job.job_id)
    assert reply.structuredContent == envelope.model_dump(mode="json")
    assert server._refs_for(str(path), {}) == original
    for file in manager._root.glob(f"{job.job_id}*.json"):
        assert path.name.encode() not in file.read_bytes()
    path.write_bytes(b"replacement")
    with pytest.raises(AddressError, match="过期.*refs"):
        parse_address("@event1", server._refs_for(str(path), {}))
    assert server._refs_for(str(path), {"event1": "f=1"}) == {"event1": "f=1"}
    path.unlink()
    assert not server._refs_for(str(path), {})


def test_released_large_result_does_not_stay_in_job_or_future(manager, monkeypatch):
    import gc
    import weakref
    seen = []

    class Payload(dict):
        pass

    def analyze(job):
        data = Payload(data={"x": 1})
        seen.append(weakref.ref(data))
        return data, [("frame", b"x" * (3 * 1024 * 1024))]

    monkeypatch.setattr(manager, "_run_with_memory_retry", analyze)
    job = manager.submit("capability", {}, timeout_seconds=5, persistent=True)
    assert job.future.result(5) is job.result is None
    gc.collect()
    assert seen[0]() is None
    assert len(manager.result(job.job_id)[1][0][1]) == 3 * 1024 * 1024


def test_dense_reference_tables_and_individual_expiry(manager, monkeypatch):
    monkeypatch.setattr(server, "_MAX_TOTAL_REFS", 4)
    monkeypatch.setattr(server, "_MAX_REFS_PER_MEDIA", 3)
    server._remember_refs("a", {"frame": "f=1", "event": "f=2..3"})
    server._remember_refs("b", {"one": "f=1", "two": "f=2", "three": "f=3", "four": "f=4"})
    assert not server._refs_for("a", None)
    assert set(server._refs_for("b", None)) == {"two", "three", "four"}
    now = jobs.time.time()
    server._remember_refs("b", {"two": "f=12"}, expires=now + 1)
    monkeypatch.setattr(jobs.time, "time", lambda: now + 2)
    assert server._refs_for("b", None) == {"three": "f=3", "four": "f=4"}


@pytest.mark.anyio
async def test_oversize_metadata_is_rejected_and_preserved(manager, monkeypatch):
    job = complete(manager, monkeypatch, {"data": {}})
    path = manager._record_path(job.job_id)
    with path.open("ab") as stream:
        stream.truncate(jobs.CONTROL_BYTES + 1)
    with pytest.raises(ToolError, match="MCP_JOB_INVALID"):
        await server.pixelprobe_job("get", job.job_id)
    assert manager.maintain_storage(dry_run=False)["skipped"] >= 1
    assert path.exists()
