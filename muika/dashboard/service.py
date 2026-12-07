"""本机面板 HTTP、运行快照和查询错误。"""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable
from functools import partial
from typing import TYPE_CHECKING, Literal

from aiohttp import web
from pydantic import JsonValue, TypeAdapter

from muika.models import AdapterInfo
from muika.utils.logger import logger

from .connections import Topology
from .contract import (
    BODY_LIMIT,
    INSTANCE_HEADER,
    JSON_LIMIT,
    PREFIX,
    REQUEST_HEADERS,
    ApiError,
    Context,
    Operation,
    Payload,
    Result,
    core_changed_error,
    json_bytes,
)
from .registry import dashboard_operations
from .runtime import RuntimeSampler

if TYPE_CHECKING:
    from .core import CoreDashboard


def check_token(value: str, token: str) -> bool:
    return secrets.compare_digest(value.encode(), f"Bearer {token}".encode())


Forward = Callable[[Operation, dict[str, str], JsonValue, Context], Awaitable[Result[Payload]]]


class DashboardService:
    """装配宿主本地资源、Core 与内部转发。"""

    def __init__(
        self,
        role: Literal["core", "gateway"],
        adapters: Callable[[], list[tuple[AdapterInfo, bool]]],
        instance: Callable[[], str | None],
        topology: Callable[[], Topology] | None = None,
        *,
        core: CoreDashboard | None = None,
        forward: Forward | None = None,
    ) -> None:
        self.role = role
        self.adapters = adapters
        self.instance = instance
        self.topology = topology
        self.core = core
        self.forward = forward
        self.operations = dashboard_operations()
        self.runtime = RuntimeSampler()

    async def resource(self, op: Operation, request: web.Request) -> web.StreamResponse:
        """执行声明过的同一资源，无论宿主是 Core 还是 Gateway。"""
        path = request.match_info
        args = dict(request.query)
        if len(args) != len(request.query):
            raise ApiError(400, "查询参数重复")
        if args.keys() & path.keys():
            raise ApiError(400, "路径参数不能在查询中重复")
        args.update(path)
        expected = request.headers.get(INSTANCE_HEADER)
        instance = self.instance()
        receipt = op.id == "market.operation"

        def verify() -> None:
            if op.local or receipt:
                return
            if instance is None:
                raise ApiError(503, "Core 暂不可用")
            if self.instance() != instance or (op.needs_instance_header and expected != instance):
                raise core_changed_error()

        body: JsonValue = None
        if request.can_read_body:
            if request.content_type != "application/json":
                raise ApiError(400, "请求需使用 JSON")
            try:
                body = TypeAdapter(JsonValue).validate_json(await request.read())
            except ValueError as exc:
                raise ApiError(400, "无法解析请求正文") from exc
        ctx = Context(
            instance or "",
            {name: request.headers[name] for name in REQUEST_HEADERS if name in request.headers},
            core=self.core,
            local_service=self,
            ensure_instance_unchanged=verify,
        )
        try:
            result = (
                await self.forward(op, args, body, ctx)
                if self.forward and not op.local
                else await op.run(ctx, args, body)
            )
        except ApiError as error:
            if op.write:
                self.runtime.record_operation(op.id, error.status)
            raise
        if op.write:
            self.runtime.record_operation(op.id, op.status)
        if isinstance(result.data, web.StreamResponse):
            return result.data
        headers = result.headers.copy()
        if not op.local and not receipt and instance:
            headers[INSTANCE_HEADER] = instance
        if op.status == 204:
            return web.Response(status=204, headers=headers)
        data = json_bytes(result.data)
        if len(data) > JSON_LIMIT:
            raise ApiError(413, "返回数据超过大小上限")
        return web.Response(body=data, content_type="application/json", status=op.status, headers=headers)


async def start_dashboard_http(service: DashboardService, token: str) -> tuple[web.AppRunner, int] | None:
    """启动回环站点。绑定失败时释放面板资源。"""

    @web.middleware
    async def handle_resource(
        request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    ) -> web.StreamResponse:
        try:
            if request.path.startswith(PREFIX + "/") and not check_token(
                request.headers.get("Authorization", ""), token
            ):
                raise ApiError(401, "面板内部凭证无效")
            return await handler(request)
        except ApiError as error:
            return web.json_response(
                error.view.model_dump(exclude_none=True), status=error.status, headers=error.headers
            )
        except web.HTTPRequestEntityTooLarge:
            return web.json_response(ApiError(413, "提交内容过长").view.model_dump(exclude_none=True), status=413)
        except web.HTTPMethodNotAllowed as error:
            return web.json_response(
                ApiError(405, "此资源不支持该方法").view.model_dump(exclude_none=True),
                status=405,
                headers={"Allow": error.headers["Allow"]},
            )
        except web.HTTPNotFound:
            if not request.path.startswith(PREFIX + "/"):
                raise
            return web.json_response(ApiError(404, "接口不存在").view.model_dump(exclude_none=True), status=404)
        except Exception as error:
            logger.warning(f"[WebUI] Dashboard operation failed: {type(error).__name__}.")
            return web.json_response(ApiError(500, "暂时无法执行操作").view.model_dump(exclude_none=True), status=500)

    app = web.Application(client_max_size=BODY_LIMIT, middlewares=[handle_resource])
    for op in service.operations.entries.values():
        app.router.add_route(op.method, op.path, partial(service.resource, op))
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=3, handler_cancellation=True)
    try:
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
    except OSError:
        await runner.cleanup()
        logger.warning("[WebUI] Could not bind the dashboard listener.")
        return None
    port = int(runner.addresses[0][1])
    logger.info(f"[WebUI] Dashboard is listening on 127.0.0.1:{port}.")
    return runner, port
