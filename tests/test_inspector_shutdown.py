"""应用关闭后不保留 Inspector 清理循环、订阅和运行中的任务。"""

import asyncio

import pytest

from app.services.inspector_service import InspectorService, InspectorSession


@pytest.mark.asyncio
async def test_inspector_shutdown_waits_for_session_workers_and_can_restart() -> None:
    """清理任务和会话任务应先结束，下一次启动可创建新的清理循环。"""
    service = InspectorService()
    service.start_cleanup_task()
    previous = service._cleanup_task
    session = InspectorSession("fixture", None)
    service.sessions[session.id] = session
    closed = set()

    async def worker(name: str) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            closed.add(name)

    session.runs.workers["test"] = asyncio.create_task(worker("run"))
    session.events.worker = asyncio.create_task(worker("events"))
    await asyncio.sleep(0)
    try:
        await service.shutdown()
        assert previous.done() and service._cleanup_task is None
        assert not service.sessions and closed == {"run", "events"}
        service.start_cleanup_task()
        assert service._cleanup_task is not previous
        await service.shutdown()
        await service.shutdown()
    finally:
        if service._cleanup_task:
            service._cleanup_task.cancel()
            await asyncio.gather(service._cleanup_task, return_exceptions=True)
        await service.close_session(session.id)


@pytest.mark.asyncio
async def test_shutdown_during_expiration(monkeypatch) -> None:
    """过期扫描跳过占用中的会话，停机等待已经开始的回收。"""
    from datetime import timedelta

    service = InspectorService()
    service._cleanup_interval = 0.01
    session = InspectorSession("fixture", None)
    session.last_used -= timedelta(hours=1)
    service.sessions[session.id] = session
    started = asyncio.Event()
    original = session.runs.close

    async def slow_close() -> None:
        started.set()
        await asyncio.sleep(0.05)
        await original()

    monkeypatch.setattr(session.runs, "close", slow_close)
    try:
        async with session.lock:
            service.start_cleanup_task()
            await asyncio.sleep(0.04)
            assert session.id in service.sessions
        await asyncio.wait_for(started.wait(), 1)
        await service.shutdown()
        assert session.runs.closed and session.events.closed
    finally:
        await service.shutdown()
