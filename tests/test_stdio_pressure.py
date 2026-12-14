"""资源不足时不丢失管道句柄，不把启动失败误判为协议故障。"""

import os
import sys
import threading

import pytest

from app.services.diagnostic_stdio import DiagnosticStdioTransport
from app.services.runtime_attempts import classify


@pytest.mark.parametrize(
    "evidence",
    [
        "BlockingIOError: [Errno 11] Resource temporarily unavailable",
        "node: pthread_create: Resource temporarily unavailable",
        "mcp-server-time: 2: Cannot fork\nexec: /python: not found",
        "RuntimeError: can't start new thread",
        "MCPCat process launch failed: BlockingIOError (errno=11)",
    ],
)
def test_spawn_pressure_is_not_a_protocol_error(evidence: str) -> None:
    """真实现场错误应优先于上层的 Connection closed。"""
    assert (
        classify(evidence + "\nMCPError: Connection closed", 134)[0] == "resource_limit"
    )


@pytest.mark.asyncio
async def test_reader_start_failure_closes_pipe(monkeypatch, tmp_path) -> None:
    """线程额度耗尽时，stderr 读写端均须回收。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "mcpcat_database_path", str(tmp_path / "data.db"))
    transport = DiagnosticStdioTransport(command=sys.executable, args=["-V"])
    descriptors = []
    original = os.pipe

    def pipe():
        pair = original()
        descriptors.extend(pair)
        return pair

    def fail(_):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(os, "pipe", pipe)
    monkeypatch.setattr(threading.Thread, "start", fail)
    with pytest.raises(RuntimeError, match="new thread"):
        async with transport.connect_session():
            pytest.fail("thread failure must prevent spawn")
    assert len(descriptors) == 2
    for fd in descriptors:
        with pytest.raises(OSError):
            os.fstat(fd)
    assert transport.log_file is None
    assert transport.attempt.category == "resource_limit"


@pytest.mark.skipif(os.name != "posix", reason="需要 poll 监听管道")
def test_stderr_reader_exits_even_if_writer_is_inherited() -> None:
    """模拟辅助进程继承 stderr 后不退出，读端应在收到停止信号后自行关闭。"""
    from unittest.mock import Mock

    from app.services.diagnostic_stdio import _drain

    read_fd, write_fd = os.pipe()
    received, stop = threading.Event(), threading.Event()
    store = Mock()
    store.record.side_effect = lambda *args, **kwargs: received.set()
    reader = threading.Thread(
        target=_drain, args=(read_fd, store, "fixture", None, stop)
    )
    reader.start()
    try:
        os.write(write_fd, b"ready\n")
        assert received.wait(2)
        stop.set()
        reader.join(2)
        assert not reader.is_alive()
        with pytest.raises(OSError):
            os.fstat(read_fd)
    finally:
        os.close(write_fd)
        reader.join(2)
