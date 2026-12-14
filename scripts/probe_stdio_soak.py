"""在隔离 Linux 容器中压测真实 stdio 代理和进程回收。"""

import argparse
import asyncio
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from app.core.config import settings
from app.services.proxy_clients import make_proxy_client_factory


def sample() -> dict:
    """采样容器进程、线程和本进程描述符，避免启动额外命令。"""
    states = []
    for path in Path("/proc").glob("[0-9]*/stat"):
        try:
            states.append(path.read_text().rsplit(")", 1)[1].split()[0])
        except OSError:
            continue
    return dict(
        processes=len(states),
        zombies=states.count("Z"),
        tasks=int(Path("/sys/fs/cgroup/pids.current").read_text()),
        fds=len(list(Path("/proc/self/fd").iterdir())),
    )


async def run(seconds: int, workers: int) -> None:
    """并行执行工具调用，等待各批次关闭并检查闲置资源。"""
    fixtures = Path(__file__).parent / "fixtures"
    configs = [
        ("node", [str(fixtures / "platform_node.mjs")]),
        (sys.executable, [str(fixtures / "platform_legacy.py")]),
        (sys.executable, [str(fixtures / "platform_legacy.py")]),
    ]
    factories = [
        make_proxy_client_factory(
            dict(
                type="stdio",
                command=cmd,
                args=args,
                env={"SOAK_HELPER": "1"} if i == 2 else {},
            ),
            server_name=f"soak-{i}",
        )
        for i, (cmd, args) in enumerate(configs)
    ]

    async def use(index: int) -> None:
        async with factories[index % len(factories)]() as client:
            assert (await client.list_tools())[0].name == "echo"
            result = await client.call_tool("echo", {"message": str(index)})
            assert result.structured_content["message"] == str(index)

    start = time.monotonic()
    count = 0
    baseline = sample()
    assert (
        baseline["processes"] == 1
    ), "请使用独立 Docker 容器，直接以 Python 作为 PID 1"
    print("baseline", baseline)
    while time.monotonic() - start < seconds:
        await asyncio.gather(*(use(count + i) for i in range(workers)))
        count += workers
        await asyncio.sleep(0.35)
        if count % (10 * workers) == 0 or count == workers:
            print(round(time.monotonic() - start, 1), count, sample())
        if sample()["zombies"] > 30:
            break
    await asyncio.sleep(3)
    print("final", count, sample())
    idle = sample()
    assert idle["processes"] == baseline["processes"] and not idle["zombies"]
    assert idle["fds"] == baseline["fds"]
    assert idle["tasks"] <= baseline["tasks"] + workers


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=600)
    parser.add_argument("--workers", type=int, default=6)
    options = parser.parse_args()
    with TemporaryDirectory() as folder:
        settings.mcpcat_database_path = str(Path(folder) / "data.db")
        asyncio.run(run(options.seconds, options.workers))
