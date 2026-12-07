"""面板资源声明、校验与响应序列化。"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from aiohttp import web
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    ValidationError,
)

if TYPE_CHECKING:
    from .core import CoreDashboard
    from .service import DashboardService

PREFIX = "/api/v1"
JSON_LIMIT = 1024 * 1024
BODY_LIMIT = 64 * 1024
INSTANCE_HEADER = "X-Panel-Core-Instance"
REQUEST_HEADERS = ("If-Match", "Idempotency-Key")
RESPONSE_HEADERS = ("ETag", "Location", "Retry-After", "Allow")


class ErrorCode(StrEnum):
    """机器可读的面板错误码。"""

    INVALID_REQUEST = "invalid_request"
    UNAUTHENTICATED = "unauthenticated"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    METHOD_NOT_ALLOWED = "method_not_allowed"
    CONFLICT = "conflict"
    REVISION_MISMATCH = "revision_mismatch"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    INVALID_FIELDS = "invalid_fields"
    REVISION_REQUIRED = "revision_required"
    BUSY = "busy"
    INTERNAL_ERROR = "internal_error"
    INVALID_UPSTREAM = "invalid_upstream"
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"
    CORE_CHANGED = "core_changed"
    OUTCOME_UNKNOWN = "outcome_unknown"


ERROR_CODES = {
    400: ErrorCode.INVALID_REQUEST,
    401: ErrorCode.UNAUTHENTICATED,
    403: ErrorCode.FORBIDDEN,
    404: ErrorCode.NOT_FOUND,
    405: ErrorCode.METHOD_NOT_ALLOWED,
    409: ErrorCode.CONFLICT,
    412: ErrorCode.REVISION_MISMATCH,
    413: ErrorCode.PAYLOAD_TOO_LARGE,
    422: ErrorCode.INVALID_FIELDS,
    428: ErrorCode.REVISION_REQUIRED,
    429: ErrorCode.BUSY,
    500: ErrorCode.INTERNAL_ERROR,
    502: ErrorCode.INVALID_UPSTREAM,
    503: ErrorCode.UNAVAILABLE,
    504: ErrorCode.TIMEOUT,
}


class Input(BaseModel):
    """面板拒绝未声明的请求字段。"""

    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)


class Empty(Input):
    """无输入的操作。"""


class FieldError(BaseModel):
    path: str
    message: str


class ErrorView(BaseModel):
    code: ErrorCode
    message: str
    fieldErrors: list[FieldError] | None = None
    receiptId: str | None = None


class AttachmentPermit(BaseModel):
    """附件在网关与本机之间的最小引用。"""

    sha: str = Field(pattern=r"^[a-f0-9]{64}$")
    mime: str | None


class ApiError(Exception):
    """跨传输层使用的资源错误。"""

    def __init__(
        self,
        status: int,
        message: str,
        *,
        code: ErrorCode | None = None,
        headers: dict[str, str] | None = None,
        fields: list[FieldError] | None = None,
        receipt: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.view = ErrorView(
            code=code or ERROR_CODES.get(status, ErrorCode.INTERNAL_ERROR),
            message=message,
            fieldErrors=fields,
            receiptId=receipt,
        )
        self.headers = headers or {}


def core_changed_error() -> ApiError:
    return ApiError(409, "Core 已切换，请刷新后重试", code=ErrorCode.CORE_CHANGED)


def require_if_match_version(expected: str | None, actual: str) -> None:
    """验证版本头，避免覆盖读取之后的写入。"""
    if expected is None:
        raise ApiError(428, "请先读取资源版本")
    if expected != actual:
        raise ApiError(412, "资源已更新，请刷新后重试")


def timestamp(value: datetime) -> str:
    return value.astimezone().isoformat()


def json_bytes(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


@dataclass
class Context:
    instance: str
    headers: Mapping[str, str]
    core: CoreDashboard | None = None
    local_service: DashboardService | None = None
    ensure_instance_unchanged: Callable[[], None] = lambda: None

    def require_core(self) -> CoreDashboard:
        """取得此请求明确绑定的 Core。"""
        if self.core is None:
            raise ApiError(503, "Core 暂不可用")
        return self.core


T = TypeVar("T")
R = TypeVar("R", covariant=True)
P = TypeVar("P", bound=Input)
B = TypeVar("B", bound=Input)


@dataclass(frozen=True)
class Result(Generic[R]):
    data: R
    headers: dict[str, str] = field(default_factory=dict)


Payload = JsonValue | web.StreamResponse
Handler = Callable[[Context, dict[str, str], JsonValue], Awaitable[Result[Payload]]]


@dataclass(frozen=True)
class Operation:
    id: str
    method: str
    path: str
    params: type[Input]
    body: type[Input]
    response: TypeAdapter[Any] | None
    public_response: TypeAdapter[Any] | None
    status: int
    errors: tuple[int, ...]
    handler: Handler
    local: bool
    binary: bool
    versioned: bool
    idempotent: bool
    path_keys: frozenset[str]

    @property
    def write(self) -> bool:
        return self.method != "GET"

    @property
    def needs_instance_header(self) -> bool:
        return not (self.local or self.binary or self.id == "market.operation")

    async def run(self, ctx: Context, params: dict[str, str], body: JsonValue) -> Result[Payload]:
        """调用领域处理函数，并在入口校验请求绑定的 Core。"""
        ctx.ensure_instance_unchanged()
        return await self.handler(ctx, params, body)


@dataclass
class Operations:
    """按领域装配的资源操作。"""

    entries: dict[str, Operation] = field(default_factory=dict)

    def add(self, operation: Operation) -> None:
        if operation.id in self.entries:
            raise ValueError(f"Duplicate operation ID: {operation.id}")
        if any((op.method, op.path) == (operation.method, operation.path) for op in self.entries.values()):
            raise ValueError(f"Duplicate HTTP route: {operation.method} {operation.path}")
        self.entries[operation.id] = operation


def _validate(model: type[P], data: object) -> P:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        fields = [
            FieldError(
                path="/" + "/".join(str(part).replace("~", "~0").replace("/", "~1") for part in e["loc"]),
                message=e["msg"],
            )
            for e in exc.errors(include_input=False)
        ]
        raise ApiError(422, "请求字段无效", fields=fields) from exc


def declare_operation(
    registry: Operations,
    name: str,
    method: str,
    path: str,
    params: type[P],
    body: type[B],
    output: type[T],
    *,
    status: int = 200,
    local: bool = False,
    binary: bool = False,
    versioned: bool = False,
    idempotent: bool = False,
    upstream: type[T] | None = None,
) -> Callable[
    [Callable[[Context, P, B], Awaitable[Result[T | web.StreamResponse]]]],
    Callable[[Context, P, B], Awaitable[Result[T | web.StreamResponse]]],
]:
    """让一个资源声明同时驱动 HTTP、远端转发和契约导出。"""
    adapter = None if status == 204 else TypeAdapter(upstream or output)
    public = TypeAdapter(output) if upstream is not None else adapter
    base_errors = {400, 401, 403, 404, 405, 409, 413, 422, 429, 500, 502, 503, 504}
    if versioned:
        base_errors.update((412, 428))

    def declare(
        handler: Callable[[Context, P, B], Awaitable[Result[T | web.StreamResponse]]],
    ) -> Callable[[Context, P, B], Awaitable[Result[T | web.StreamResponse]]]:
        async def invoke(ctx: Context, args: dict[str, str], payload: JsonValue) -> Result[Payload]:
            parsed = _validate(params, args)
            form = _validate(body, {} if body is Empty and payload is None else payload)
            result = await handler(ctx, parsed, form)
            if binary and isinstance(result.data, web.StreamResponse):
                return Result(result.data, result.headers)
            if adapter is None:
                return Result(None, result.headers)
            data = adapter.dump_python(adapter.validate_python(result.data), mode="json", by_alias=True)
            return Result(TypeAdapter(JsonValue).validate_python(data), result.headers)

        registry.add(
            Operation(
                name,
                method,
                PREFIX + path,
                params,
                body,
                adapter,
                public,
                status,
                tuple(sorted(base_errors)),
                invoke,
                local,
                binary,
                versioned,
                idempotent,
                frozenset(re.findall(r"{(\w+)}", path)),
            )
        )
        return handler

    return declare
