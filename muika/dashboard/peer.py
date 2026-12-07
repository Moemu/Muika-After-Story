"""活动 Core 的面板查询通道。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from aiohttp import ClientError, ClientSession, ClientWebSocketResponse, WSMsgType, web
from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter, ValidationError

from .contract import (
    JSON_LIMIT,
    REQUEST_HEADERS,
    RESPONSE_HEADERS,
    ApiError,
    Context,
    ErrorCode,
    ErrorView,
    Operation,
    Payload,
    Result,
    core_changed_error,
)
from .registry import dashboard_operations
from .service import check_token

PEER_PATH = "/dashboard/cores/v1"
PEER_TIMEOUT = 2
PEER_CONCURRENCY = 2

if TYPE_CHECKING:
    from .core import CoreDashboard


class ForwardRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    requestId: str
    operationId: str
    epoch: int
    coreInstance: str
    pathParams: dict[str, str]
    query: dict[str, str]
    headers: dict[str, str]
    body: JsonValue = None


class ForwardResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    requestId: str
    status: int
    headers: dict[str, str]
    body: JsonValue = None


Forwarder = Callable[[ForwardRequest, Callable[[], None]], Awaitable[ForwardResponse]]

RESPONSES: TypeAdapter[ForwardResponse] = TypeAdapter(ForwardResponse)
REQUESTS: TypeAdapter[ForwardRequest] = TypeAdapter(ForwardRequest)


@dataclass(eq=False)
class Peer:
    socket: web.WebSocketResponse
    versioned: bool
    pending: dict[str, asyncio.Future[ForwardResponse]] = field(default_factory=dict)


class GatewayDashboardPeers:
    """将面板 WS 绑定到 Gateway 当前认证的业务连接。"""

    def __init__(
        self,
        token: str,
        lookup: Callable[[str, str], object | None],
        active: Callable[[], tuple[object, int] | None],
    ) -> None:
        self.token = token
        self.lookup = lookup
        self.active = active
        self.peers: dict[int, Peer] = {}
        self.current_peer: Peer | None = None
        self.current_epoch: int | None = None
        self.current_instance: str | None = None
        self.stopping = False

    def instance(self) -> str | None:
        active = self.active()
        peer = self.peers.get(id(active[0])) if active else None
        if peer is not None and (not peer.socket.prepared or peer.socket.closed):
            peer = None
        epoch = active[1] if active else None
        if self.current_peer is not peer or self.current_epoch != epoch:
            self.current_peer, self.current_epoch = peer, epoch
            self.current_instance = uuid4().hex if peer else None
        return self.current_instance

    async def connect(self, request: web.Request) -> web.WebSocketResponse:
        if not check_token(request.headers.get("Authorization", ""), self.token):
            raise web.HTTPUnauthorized()
        node = self.lookup(request.headers.get("X-Core-Name", ""), request.headers.get("X-Node-ID", ""))
        if self.stopping or node is None or id(node) in self.peers:
            raise web.HTTPConflict()
        key = id(node)
        socket = web.WebSocketResponse(heartbeat=20, max_msg_size=JSON_LIMIT)
        peer = Peer(socket, request.headers.get("X-Panel-Protocol") == "2")
        self.peers[key] = peer
        try:
            await socket.prepare(request)
            async for frame in socket:
                if frame.type is not WSMsgType.TEXT:
                    break
                try:
                    reply = RESPONSES.validate_json(frame.data)
                except ValidationError:
                    break
                future = peer.pending.get(reply.requestId)
                if future is not None and not future.done():
                    future.set_result(reply)
        finally:
            if self.peers.get(key) is peer:
                self.peers.pop(key)
            for future in peer.pending.values():
                future.cancel()
            await socket.close()
        return socket

    async def disconnect(self, node: object) -> None:
        peer = self.peers.pop(id(node), None)
        if peer is not None:
            await peer.socket.close()

    async def stop(self) -> None:
        self.stopping = True
        await asyncio.gather(*(peer.socket.close() for peer in self.peers.values()))

    def _destination(self, instance: str, target: tuple[object, int] | None) -> tuple[Peer, int]:
        if target:
            node, epoch = target
            peer = self.peers.get(id(node))
            if peer is None or not peer.socket.prepared or peer.socket.closed:
                raise ApiError(503, "原 Core 当前不可用，结果待核对")
            return peer, epoch
        if self.instance() != instance or self.current_peer is None or self.current_epoch is None:
            raise core_changed_error()
        return self.current_peer, self.current_epoch

    async def forward(
        self,
        op: Operation,
        args: dict[str, str],
        body: JsonValue,
        ctx: Context,
        target: tuple[object, int] | None = None,
    ) -> Result[Payload]:
        """转发声明的业务操作，并按操作状态校验回执。"""
        peer, epoch = self._destination(ctx.instance, target)
        if not peer.versioned:
            raise ApiError(503, "活动 Core 尚未支持此面板版本")
        if len(peer.pending) >= PEER_CONCURRENCY:
            raise ApiError(429, "Core 面板操作过多，请稍后重试", headers={"Retry-After": "1"})
        path_keys = op.path_keys
        request = ForwardRequest(
            requestId=uuid4().hex,
            operationId=op.id,
            epoch=epoch,
            coreInstance=ctx.instance,
            pathParams={key: args[key] for key in path_keys},
            query={key: value for key, value in args.items() if key not in path_keys},
            headers=dict(ctx.headers),
            body=body,
        )
        future = asyncio.get_running_loop().create_future()
        peer.pending[request.requestId] = future
        try:
            async with asyncio.timeout(5 if op.write else PEER_TIMEOUT):
                await peer.socket.send_str(request.model_dump_json())
                reply = await asyncio.shield(future)
        except (TimeoutError, OSError, RuntimeError, asyncio.CancelledError) as exc:
            if isinstance(exc, asyncio.CancelledError) and not future.cancelled():
                raise
            if op.write:
                raise ApiError(
                    504,
                    "结果待核对，请查看原 Core",
                    code=ErrorCode.OUTCOME_UNKNOWN,
                    receipt=ctx.headers.get("Idempotency-Key"),
                ) from exc
            raise ApiError(504 if isinstance(exc, TimeoutError) else 503, "Core 查询暂不可用") from exc
        finally:
            peer.pending.pop(request.requestId, None)
            future.cancel()
        if not op.write:
            ctx.ensure_instance_unchanged()
            if target and self._destination(ctx.instance, target)[0] is not peer:
                raise ApiError(503, "原 Core 当前不可用，结果待核对")
        if not reply.headers.keys() <= set(RESPONSE_HEADERS):
            raise ApiError(502, "Core 响应格式不正确")
        if reply.status in op.errors:
            try:
                error = ErrorView.model_validate(reply.body)
            except ValidationError as exc:
                raise ApiError(502, "Core 错误回执不符合契约") from exc
            raise ApiError(
                reply.status,
                error.message,
                code=error.code,
                headers=reply.headers,
                fields=error.fieldErrors,
                receipt=error.receiptId,
            )
        if reply.status != op.status:
            raise ApiError(502, "Core 响应状态不符合契约")
        if op.response is None:
            return Result(reply.body, reply.headers)
        try:
            payload = op.response.dump_python(op.response.validate_python(reply.body), mode="json", by_alias=True)
            return Result(TypeAdapter(JsonValue).validate_python(payload), reply.headers)
        except ValidationError as exc:
            raise ApiError(502, "Core 响应正文不符合契约") from exc


async def _serve_core_peer(
    socket: ClientWebSocketResponse,
    connected: Callable[[], bool],
    active_epoch: Callable[[], int | None],
    forward: Forwarder,
) -> None:
    """接收该连接的面板请求，并在连接结束时回收查询。"""
    tasks: set[asyncio.Task[None]] = set()

    def active(epoch: int) -> bool:
        return connected() and active_epoch() == epoch

    try:
        while connected():
            try:
                frame = await socket.receive(timeout=1)
            except TimeoutError:
                continue
            if frame.type is not WSMsgType.TEXT:
                break
            request = REQUESTS.validate_json(frame.data)
            if len(tasks) >= PEER_CONCURRENCY:
                await _reply_busy(socket, request)
                continue
            verify_epoch = (lambda _epoch: connected()) if request.operationId == "market.operation" else active
            task = asyncio.create_task(_send_forward_reply(socket, request, verify_epoch, forward))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _send_forward_reply(
    socket: ClientWebSocketResponse,
    request: ForwardRequest,
    active: Callable[[int], bool],
    forward: Forwarder,
) -> None:
    def verify() -> None:
        if not active(request.epoch):
            raise core_changed_error()

    try:
        reply = await forward(request, verify)
    except ApiError as error:
        reply = ForwardResponse(
            requestId=request.requestId,
            status=error.status,
            headers=error.headers,
            body=error.view.model_dump(mode="json"),
        )
    except Exception:
        reply = ForwardResponse(
            requestId=request.requestId,
            status=500,
            headers={},
            body=ApiError(500, "Core 操作失败").view.model_dump(mode="json"),
        )
    data = reply.model_dump_json()
    if len(data.encode()) > JSON_LIMIT:
        reply = ForwardResponse(
            requestId=request.requestId,
            status=413,
            headers={},
            body=ApiError(413, "返回数据超过大小上限").view.model_dump(mode="json"),
        )
        data = reply.model_dump_json()
    try:
        await socket.send_str(data)
    except (ClientError, OSError, RuntimeError):
        await socket.close()


async def _reply_busy(socket: ClientWebSocketResponse, request: ForwardRequest) -> None:
    error = ApiError(429, "Core 面板操作过多，请稍后重试")
    await socket.send_json(
        {
            "requestId": request.requestId,
            "status": 429,
            "headers": {"Retry-After": "1"},
            "body": error.view.model_dump(mode="json"),
        }
    )


def core_forwarder(core: CoreDashboard) -> Forwarder:
    """绑定 Core 已声明的操作，供现有面板连接调用。"""
    registry = dashboard_operations()

    async def forward(request: ForwardRequest, verify: Callable[[], None]) -> ForwardResponse:
        op = registry.entries.get(request.operationId)
        if op is None or op.local:
            raise ApiError(404, "Core 上没有此操作")
        if request.pathParams.keys() != op.path_keys or request.pathParams.keys() & request.query.keys():
            raise ApiError(400, "Core 操作的路径参数无效")
        if not request.headers.keys() <= set(REQUEST_HEADERS):
            raise ApiError(400, "Core 操作含未声明的请求头")
        ctx = Context(request.coreInstance, request.headers, core=core, ensure_instance_unchanged=verify)
        result = await op.run(ctx, {**request.query, **request.pathParams}, request.body)
        if isinstance(result.data, web.StreamResponse):
            raise ApiError(502, "文件流不可经面板连接转发")
        return ForwardResponse(requestId=request.requestId, status=op.status, headers=result.headers, body=result.data)

    return forward


async def connect_dashboard_peer(
    gateway_url: str,
    token: str,
    name: str,
    origin: str,
    connection: Callable[[], object | None],
    active_epoch: Callable[[], int | None],
    forward: Forwarder,
) -> None:
    """在业务连接注册后建立面板 WS 并按活动任期响应。"""
    endpoint = urlsplit(gateway_url)
    if not endpoint.path.endswith("/cores"):
        return
    target = urlunsplit(endpoint._replace(path=endpoint.path.removesuffix("/cores") + PEER_PATH, query="", fragment=""))
    headers = {"Authorization": f"Bearer {token}", "X-Core-Name": name, "X-Node-ID": origin}
    headers["X-Panel-Protocol"] = "2"
    delay = 0.0
    async with ClientSession(headers=headers) as client:
        while True:
            if delay:
                await asyncio.sleep(delay)
            delay = min(delay * 2, 5) if delay else 0.25
            link = connection()
            if link is None:
                continue
            try:
                async with client.ws_connect(target, heartbeat=20, max_msg_size=JSON_LIMIT) as socket:
                    delay = 0.25
                    await _serve_core_peer(socket, lambda: connection() is link, active_epoch, forward)
            except (ClientError, OSError, TimeoutError, ValidationError):
                pass
