import asyncio
from types import SimpleNamespace

import pytest

from app.models.mcp_config import CatalogConfig
from app.services.catalog_provider import CatalogProvider


@pytest.mark.asyncio
async def test_catalog_tool_cache_avoids_relisting(monkeypatch):
    provider = CatalogProvider(SimpleNamespace(server_info={}), CatalogConfig())
    calls = {"n": 0}

    async def compute():
        calls["n"] += 1
        return []

    monkeypatch.setattr(provider, "_compute_unfiltered_tools", compute)
    await provider.unfiltered_tools()
    await provider.unfiltered_tools()
    assert calls["n"] == 1  # 第二次命中缓存，不再重算
    await provider.force_refresh()
    assert calls["n"] == 2  # 刷新强制重算


@pytest.mark.asyncio
async def test_catalog_bounds_local_process_bursts(monkeypatch) -> None:
    """刷新大量本地来源时限制同时启动数，单个失败不阻塞后续来源。"""
    servers = {
        str(i): dict(
            status="running",
            config=dict(type="stdio", expose_in_catalog=True),
            mcp=object(),
        )
        for i in range(20)
    }
    provider = CatalogProvider(SimpleNamespace(server_info=servers), CatalogConfig())
    active = peak = 0
    visited = set()

    async def inspect(name, info):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        visited.add(name)
        try:
            await asyncio.sleep(0)
            if name == "0":
                raise RuntimeError("fixture")
            return []
        finally:
            active -= 1

    monkeypatch.setattr(provider, "_list_server_tools", inspect)
    await provider.force_refresh()
    assert visited == set(servers)
    assert 1 < peak <= 4
