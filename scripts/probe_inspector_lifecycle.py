"""在临时 MCPCat 实例并发运行长调用、主动取消、进程崩溃与目录刷新。"""

import asyncio
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx2

from scripts.probe_fastmcp_network import serve_app
from scripts.probe_network_commands import prepare
from scripts.probe_stdio_soak import sample


async def add_sources(api: httpx2.AsyncClient, root: Path) -> None:
    """用相同的无副作用工具模拟不同退出路径。"""
    for name, env in {
        "slow": {"SOAK_DELAY": "35"},
        "cancel": {"SOAK_DELAY": "12"},
        "crash": {"SOAK_EXIT": "1"},
        "quick": {},
    }.items():
        config = {
            "type": "stdio",
            "command": sys.executable,
            "args": [str(Path(__file__).parent / "fixtures/platform_legacy.py")],
            "env": {**env, "SOAK_HELPER": "1", "SOAK_CALLS": str(root / name)},
            "timeout": 60,
            "require_auth": True,
            "expose_in_catalog": True,
        }
        response = await api.post("/api/servers", json={"name": name, "config": config})
        response.raise_for_status()


async def invoke(
    api: httpx2.AsyncClient, root: Path, name: str, tag: str
) -> int | None:
    """通过浏览器使用的 runs 接口轮询终态，核验调用归属与不重放。"""
    path = "/api/inspector/sessions"
    resp = await api.post(path, json={"server_name": name})
    resp.raise_for_status()
    session = path + "/" + resp.json()["session_id"]
    try:
        tools = await api.get(session + "/tools")
        assert tools.json()["tools"][0]["name"] == "echo"
        run = await api.post(
            session + "/runs", json={"tool": "echo", "arguments": {"message": tag}}
        )
        run.raise_for_status()
        url = session + "/runs/" + run.json()["id"]
        for _ in range(300):
            state = (await api.get(url)).json()
            if state["status"] not in {"queued", "working"}:
                break
            if (
                name == "cancel"
                and (root / name).exists()
                and tag in (root / name).read_text().splitlines()
            ):
                (await api.post(url + "/cancel")).raise_for_status()
            await asyncio.sleep(0.25)
        if name in {"cancel", "crash"}:
            assert state["status"] in (
                {"unconfirmed", "cancelled"} if name == "cancel" else {"failed"}
            ), state
            return None
        assert state["status"] == "completed", state
        value = state["result"]["structuredContent"]
        assert value["message"] == tag, value
        return value["pid"]
    finally:
        (await api.delete(session)).raise_for_status()


async def verify(
    api: httpx2.AsyncClient, reader: httpx2.AsyncClient, root: Path, manager: Any
) -> None:
    """让多个身份的长请求跨越并发清理和目录刷新。"""
    await add_sources(api, root)
    print("starting", sample())
    expected = {name: [] for name in ("slow", "cancel", "crash", "quick")}

    async def group(name: str, count: int) -> None:
        for i in range(count):
            tags = [f"{name}-{i}-{j}" for j in range(2)]
            expected[name].extend(tags)
            pids = await asyncio.gather(
                invoke(api, root, name, tags[0]), invoke(reader, root, name, tags[1])
            )
            if name in {"slow", "quick"}:
                assert len(set(pids)) == 2
            print(name, i + 1, sample())
            await asyncio.sleep(0.5)

    async def refresh() -> None:
        assert manager.catalog_service
        for _ in range(8):
            await manager.catalog_service.refresh_index()
            assert manager.catalog_service.tool_count == 4
            await asyncio.sleep(4)

    await asyncio.gather(
        group("slow", 2),
        group("cancel", 3),
        group("crash", 2),
        group("quick", 12),
        refresh(),
    )
    for name, tags in expected.items():
        assert sorted((root / name).read_text().splitlines()) == sorted(tags), name
    await asyncio.sleep(6)
    print("idle", sample())
    assert sample()["processes"] == 1
    print("PASS: isolated calls, cancellation, crash, refresh, no replay")


async def main() -> None:
    """只使用一次性数据库与随机本地身份。"""
    with TemporaryDirectory() as folder:
        root = Path(folder)
        app, read, key = prepare(root)
        async with serve_app(app) as base:
            app.state.port = int(base.rsplit(":", 1)[1])
            async with httpx2.AsyncClient(
                base_url=base, headers={"Mcpcat-Key": key}, timeout=90
            ) as api, httpx2.AsyncClient(
                base_url=base, headers={"Mcpcat-Key": read}, timeout=90
            ) as reader:
                await verify(api, reader, root, app.state.server_manager)


if __name__ == "__main__":
    asyncio.run(main())
