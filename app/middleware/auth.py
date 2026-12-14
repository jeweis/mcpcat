"""认证中间件"""

import logging
import re
from typing import List, Pattern

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.exceptions.auth import AuthenticationError, PermissionDeniedError
from app.models.mcp_config import PermissionType
from app.models.skills_mcp_config import SkillsMCPConfig
from app.services.config_service import ConfigService
from app.services.security_service import security_service

logger = logging.getLogger(__name__)


class AuthMiddleware(BaseHTTPMiddleware):
    """API Key认证中间件"""

    def __init__(self, app, public_paths: List[str] = None):
        super().__init__(app)

        # 配置服务实例
        self.config_service = ConfigService()

        # 公开路径（无需认证）
        self.public_paths = public_paths or [
            r"^/$",  # 根路径
            r"^/ui/.*",  # 前端资源
            r"^/static/.*",  # 静态文件
            r"^/api/health$",  # 健康检查
            r"^/api/skills/bootstrap$",  # CLI 连接发现（不含凭证）
            r"^/api/auth/verify$",  # 登录验证
            r"^/api/auth/config$",  # 认证配置
            r"^/api/auth/first-run-keys$",  # 首次运行Key获取
            r"^/api/auth/feishu/status$",  # 飞书登录状态查询
            r"^/api/auth/feishu/authorize-url$",  # 飞书授权链接生成
            r"^/api/auth/feishu/login$",  # 飞书授权码登录
            r"^/api/auth/wecom/(status|authorize-url|callback|login)$",
            r"^/api/oauth/callback/",  # OAuth 自动回调（第三方重定向，无 Key header）
        ]

        # 编译正则表达式
        self.public_patterns: List[Pattern] = [
            re.compile(pattern) for pattern in self.public_paths
        ]

        # 权限映射：路径模式 -> 所需权限
        # 注意：更具体的模式应该放在前面，因为会按顺序匹配
        self.permission_map = {
            # Inspector 的协议读取/工具调用使用与 MCP 相同的 READ 身份。
            r"^/api/inspector/.*": PermissionType.READ,
            # 管理API - write权限 (飞书登录与团队成员管理)
            r"^/api/admin/.*": PermissionType.WRITE,
            # 管理API - write权限 (具体的操作端点)
            r"^/api/servers/[^/]+/start$": PermissionType.WRITE,
            r"^/api/servers/[^/]+/stop$": PermissionType.WRITE,
            r"^/api/servers/[^/]+/restart$": PermissionType.WRITE,
            r"^/api/servers/[^/]+/meta$": PermissionType.WRITE,
            # 管理API - read权限 (查看端点)
            r"^/api/servers/[^/]+/health$": PermissionType.READ,
            r"^/api/servers/[^/]+/config$": PermissionType.READ,
            # Catalog API - read权限
            r"^/api/catalog/status$": PermissionType.READ,
            r"^/api/catalog/search": PermissionType.READ,
            # Catalog API - write权限
            r"^/api/catalog/refresh$": PermissionType.WRITE,
            r"^/api/catalog/call$": PermissionType.READ,
            # 与普通 MCP 调用一致；只允许已发布版本的明确绑定，仍需确认。
            r"^/api/apps/[^/]+/versions/[^/]+/preview-call$": PermissionType.READ,
            # MCP协议端点 - read权限
            r"^/mcp/[^/]+(?:/.*)?$": PermissionType.READ,
            # SSE端点 - read权限
            r"^/sse/[^/]+.*": PermissionType.READ,
        }

        # 编译权限映射的正则表达式
        self.permission_patterns = {
            re.compile(pattern): permission
            for pattern, permission in self.permission_map.items()
        }

    def is_public_path(self, path: str) -> bool:
        """检查路径是否为公开路径"""
        return any(pattern.match(path) for pattern in self.public_patterns)

    def is_mcp_server_public(
        self, path: str, skills_runtime=None, code_runtime=None, apps_runtime=None
    ) -> bool:
        """
        检查MCP服务器端点是否配置为公开访问

        Args:
            path: 请求路径

        Returns:
            bool: 如果服务器配置为不需要认证则返回True
        """
        mcp_match = re.match(r"^/mcp/([^/]+)", path)
        sse_match = re.match(r"^/sse/([^/]+)", path)
        match = mcp_match or sse_match
        if not match:
            return False

        server_name = match.group(1)
        if (
            mcp_match
            and apps_runtime is not None
            and apps_runtime.http_app is not None
            and server_name == apps_runtime.config.path_name
        ):
            from app.services.apps_mcp_settings import apps_mcp_config

            return apps_runtime.available() and not apps_mcp_config().require_auth
        if (
            mcp_match
            and code_runtime is not None
            and code_runtime.http_app is not None
            and server_name == code_runtime.config.path_name
        ):
            return False
        if (
            mcp_match
            and skills_runtime is not None
            and skills_runtime.http_app is not None
            and server_name == skills_runtime.config.path_name
        ):
            try:
                skills = SkillsMCPConfig.model_validate(
                    self.config_service.get_setting_section("skills_mcp", {}) or {}
                )
                return skills_runtime.available() and not skills.require_auth
            except ValueError:
                return False
        if self._is_catalog_server(server_name):
            return self._check_catalog_auth_config()
        return self._check_server_auth_config(server_name)

    def _check_server_auth_config(self, server_name: str) -> bool:
        """
        检查指定服务器的认证配置

        Args:
            server_name: 服务器名称

        Returns:
            bool: 如果服务器配置为不需要认证则返回True
        """
        try:
            server_config = self.config_service.get_server_config(server_name) or {}

            # 默认需要认证，除非明确配置为不需要
            require_auth = server_config.get("require_auth", True)
            return not require_auth

        except Exception as e:
            logger.error(f"检查服务器认证配置时出错: {e}")
            # 出错时默认需要认证，更安全
            return False

    def _is_catalog_server(self, server_name: str) -> bool:
        """判断是否为 Catalog 端点"""
        try:
            catalog = self.config_service.get_setting_section("catalog", {})
            if isinstance(catalog, dict):
                return server_name == catalog.get("path_name", "mcpcat")
            return server_name == "mcpcat"
        except Exception:
            return server_name == "mcpcat"

    def _check_catalog_auth_config(self) -> bool:
        """检查 Catalog 认证配置"""
        try:
            catalog = self.config_service.get_setting_section("catalog", {})
            if isinstance(catalog, dict):
                require_auth = catalog.get("require_auth", True)
                return not require_auth
            return False
        except Exception as e:
            logger.error(f"检查 Catalog 认证配置时出错: {e}")
            return False

    def get_required_permission(self, path: str, method: str) -> PermissionType:
        """
        获取路径所需的权限

        Args:
            path: 请求路径
            method: HTTP方法

        Returns:
            PermissionType: 所需权限，默认为READ
        """
        # 检查特定的权限映射
        for pattern, permission in self.permission_patterns.items():
            if pattern.match(path):
                return permission

        # 对于API管理端点，根据HTTP方法和路径判断权限
        if path.startswith("/api/servers"):
            method_upper = method.upper()

            # GET /api/servers - 列出服务器 (read权限)
            if path == "/api/servers" and method_upper == "GET":
                return PermissionType.READ

            # POST /api/servers - 添加服务器 (write权限)
            if path == "/api/servers" and method_upper == "POST":
                return PermissionType.WRITE

            # GET /api/servers/{name} - 获取服务器详情 (read权限)
            if path.startswith("/api/servers/") and method_upper == "GET":
                return PermissionType.READ

            # PUT /api/servers/{name} - 更新服务器 (write权限)
            # DELETE /api/servers/{name} - 删除服务器 (write权限)
            if path.startswith("/api/servers/") and method_upper in ["PUT", "DELETE"]:
                return PermissionType.WRITE

        # 默认情况下，POST/PUT/DELETE需要write权限，GET需要read权限
        if method.upper() in ["POST", "PUT", "DELETE"]:
            return PermissionType.WRITE
        else:
            return PermissionType.READ

    async def dispatch(self, request: Request, call_next):
        """中间件主要逻辑"""
        path = request.url.path
        method = request.method

        # 检查是否为公开路径
        if self.is_public_path(path):
            return await call_next(request)

        # 检查是否为配置为公开的MCP服务器端点
        if self.is_mcp_server_public(
            path,
            getattr(request.app.state, "skills_mcp_runtime", None),
            getattr(request.app.state, "code_mode_runtime", None),
            getattr(request.app.state, "apps_mcp_runtime", None),
        ):
            logger.debug(f"MCP服务器端点无需认证: {method} {path}")
            return await call_next(request)

        try:
            # 获取动态认证头名称
            auth_header_name = security_service.get_auth_header_name()

            # 获取API Key
            api_key = request.headers.get(auth_header_name)
            if not api_key:
                logger.warning(f"未提供API Key: {method} {path}")
                return JSONResponse(
                    status_code=401,
                    content={"detail": "API Key required"},
                    headers={"WWW-Authenticate": auth_header_name},
                )

            # 验证API Key
            key_config = security_service.verify_api_key(api_key)
            if not key_config:
                logger.warning(f"无效的API Key: {method} {path}")
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid API Key"},
                    headers={"WWW-Authenticate": auth_header_name},
                )

            # 检查权限
            required_permission = self.get_required_permission(path, method)
            if not security_service.has_permission(key_config, required_permission):
                logger.warning(f"权限不足: {key_config.name} 尝试访问 {method} {path}")
                return JSONResponse(
                    status_code=403, content={"detail": "Permission denied"}
                )

            # 将用户信息添加到请求状态中
            request.state.user = {
                "name": key_config.name,
                "permission": key_config.permission.value,
                "api_key": api_key,
            }

            # 记录成功的认证
            logger.debug(
                f"认证成功: {key_config.name} ({key_config.permission.value}) -> {method} {path}"
            )

        except Exception as e:
            logger.error(f"认证中间件出错: {e}")
            return JSONResponse(
                status_code=500, content={"detail": "Authentication error"}
            )

        # 认证已完成。取消流式请求时客户端可能在响应头发送前离开。
        try:
            return await call_next(request)
        except RuntimeError as error:
            if str(error) == "No response returned." and await request.is_disconnected():
                return Response(status_code=499)
            raise


def get_current_user(request: Request) -> dict:
    """
    从请求中获取当前用户信息

    Args:
        request: FastAPI请求对象

    Returns:
        dict: 用户信息
    """
    return getattr(request.state, "user", None)


def require_permission(required_permission: PermissionType):
    """
    权限检查装饰器

    Args:
        required_permission: 所需权限
    """

    def decorator(func):
        async def wrapper(*args, **kwargs):
            # 从参数中找到request对象
            request = None
            for arg in args:
                if isinstance(arg, Request):
                    request = arg
                    break

            if not request:
                raise AuthenticationError("Request object not found")

            user = get_current_user(request)
            if not user:
                raise AuthenticationError("User not authenticated")

            # 检查权限
            user_permission = PermissionType(user["permission"])
            if user_permission == PermissionType.WRITE:
                # write权限可以访问所有内容
                pass
            elif user_permission != required_permission:
                raise PermissionDeniedError(
                    f"Requires {required_permission.value} permission"
                )

            return await func(*args, **kwargs)

        return wrapper

    return decorator
