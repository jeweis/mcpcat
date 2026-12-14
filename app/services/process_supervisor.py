"""stdio 进程监督器。stdout 完全由子进程占用，元数据使用独立私有文件。"""

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

if __package__:
    from app.services.runtime_process_probe import inspect_process
else:
    from runtime_process_probe import inspect_process


def report(path: Path, **data: object) -> None:
    """只报告进程身份与状态，不输出 argv 或环境变量。"""
    temporary = path.with_suffix(".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(data, stream)
    temporary.replace(path)


def enable_subreaper() -> bool:
    """仅让单条连接的 Linux 监督进程接管它自己的孤儿后代。"""
    if sys.platform != "linux":
        return False
    try:
        import ctypes

        pr_set_child_subreaper = 36
        libc = ctypes.CDLL(None)
        if libc.prctl(pr_set_child_subreaper, 1, 0, 0, 0) == 0:
            return True
    except (ImportError, AttributeError, OSError):
        pass
    print("MCPCat: subreaper unavailable; use container init", file=sys.stderr)
    return False


def adopted_children(leader: int | None = None) -> list[int]:
    """只收割已退出的孤儿，直接启动的程序保留给 Popen.wait。"""
    try:
        children = Path(f"/proc/self/task/{os.getpid()}/children").read_text()
    except OSError:
        return []
    alive = []
    for pid in map(int, children.split()):
        if pid != leader:
            with suppress(ChildProcessError):
                if os.waitpid(pid, os.WNOHANG)[0] == 0:
                    alive.append(pid)
    return alive


def finish_descendants(stopping: Callable[[], bool]) -> None:
    """允许启动器把协议交给后代，等 SDK 关闭输入或发出终止信号再回收。"""
    import select

    # 释放本进程的写端，无协议后代时 SDK 才能立即收到 EOF。
    os.close(sys.stdout.fileno())
    poll = select.poll()
    poll.register(sys.stdin, select.POLLHUP | select.POLLERR)
    started = None
    signalled = set()
    while True:
        pids = adopted_children()
        if not pids:
            return
        if started is None:
            if not stopping() and not poll.poll(50):
                continue
            started = time.monotonic()
        elapsed = time.monotonic() - started
        for pid in pids:
            sig = signal.SIGTERM if elapsed < 0.25 else signal.SIGKILL
            if (pid, sig) in signalled:
                continue
            with suppress(ProcessLookupError, PermissionError):
                os.kill(pid, sig)
                signalled.add((pid, sig))
        if elapsed >= 1:
            return
        time.sleep(0.01)


def monitor(
    child: subprocess.Popen,
    path: Path,
    subreaper: bool,
    stopping: Callable[[], float | None],
) -> dict:
    """保留直接子进程的退出状态，在 SDK 强杀进程组之前留出收尾时间。"""
    observed = {}
    sent_term = False
    while child.poll() is None:
        if (shutdown := stopping()) is not None:
            if not sent_term:
                child.terminate()
                sent_term = True
            elif time.monotonic() - shutdown > 0.4:
                child.kill()
        if subreaper:
            adopted_children(child.pid)
        current = inspect_process(child.pid, path.parent)
        if current and current != observed:
            observed = current
            report(path, pid=child.pid, exit_code=None, observed=observed)
        time.sleep(0.05)
    return observed


def main() -> int:
    """透明连接 stdin/stdout/stderr，等待并报告真实上游退出码。"""
    path = Path(sys.argv[1])
    subreaper = enable_subreaper()
    try:
        child = subprocess.Popen(
            sys.argv[2:],
            stdin=sys.stdin.buffer,
            stdout=sys.stdout.buffer,
            stderr=sys.stderr.buffer,
        )
    except OSError as error:
        report(path, exit_code=127, error=type(error).__name__)
        print(
            f"MCPCat process launch failed: {type(error).__name__} (errno={error.errno})",
            file=sys.stderr,
        )
        return 127
    report(path, pid=child.pid, exit_code=None)
    shutdown = None

    def terminate(*_):
        nonlocal shutdown
        if shutdown is None:
            shutdown = time.monotonic()

    if os.name == "posix":
        signal.signal(signal.SIGTERM, terminate)
    observed = monitor(child, path, subreaper, lambda: shutdown)
    code = child.wait()
    if subreaper:
        finish_descendants(lambda: shutdown is not None)
    report(
        path,
        pid=child.pid,
        exit_code=code,
        shutdown=shutdown is not None,
        observed=observed,
    )
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(main())
