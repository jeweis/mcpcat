"""认证成功后的客户端断开与应用异常必须分开处理。"""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request

from app.middleware.auth import AuthMiddleware, PermissionType, security_service


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnected", [True, False])
async def test_no_response_after_auth(monkeypatch, disconnected: bool) -> None:
    """只在断开连接得到确认时处理无响应异常。"""
    app = FastAPI()
    middleware = AuthMiddleware(app)
    user = SimpleNamespace(name="fixture", permission=PermissionType.WRITE)
    monkeypatch.setattr(security_service, "get_auth_header_name", lambda: "test")
    monkeypatch.setattr(security_service, "verify_api_key", lambda _: user)
    monkeypatch.setattr(security_service, "has_permission", lambda *_: True)

    async def receive() -> dict:
        return {"type": "http.disconnect" if disconnected else "http.request"}

    request = Request(
        dict(
            type="http",
            method="GET",
            path="/api/servers",
            app=app,
            headers=[(b"test", b"fixture")],
        ),
        receive,
    )

    async def fail(_: Request) -> None:
        raise RuntimeError("No response returned.")

    if disconnected:
        assert (await middleware.dispatch(request, fail)).status_code == 499
    else:
        with pytest.raises(RuntimeError, match="No response"):
            await middleware.dispatch(request, fail)
