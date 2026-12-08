"""市场目录和由发起 Core 持有的后台操作回执。"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import BaseModel, Field, ValidationError

from muika.utils.logger import logger

from .contract import (
    ApiError,
    Context,
    Empty,
    Input,
    Operations,
    Result,
    declare_operation,
    json_bytes,
)

if TYPE_CHECKING:
    from .core import CoreDashboard

routes = Operations()
Action = Literal["refresh", "install", "update", "remove"]
State = Literal["queued", "running", "succeeded", "failed", "needs_reconciliation"]


class MarketEntry(BaseModel):
    id: str
    kind: Literal["plugin", "template"]
    description: str
    repository: str
    source: Literal["release", "branch"]
    branch: str | None
    entry: str | None
    withdrawn: str | None


class MarketInstallation(BaseModel):
    id: str
    repository: str
    ref: str
    sha: str
    filename: str
    status: Literal["loaded", "unloaded", "missing"]
    withdrawn: str | None


class MarketCatalog(BaseModel):
    target: str
    entries: list[MarketEntry]
    installed: list[MarketInstallation]


class MarketOperationRequest(Input):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,38}/[a-z0-9_.-]{1,100}$")
    action: Literal["install", "update", "remove"]


class MarketOperationQuery(Input):
    id: UUID
    nodeId: str


class MarketOperation(BaseModel):
    id: str
    nodeId: str
    action: Action
    entryId: str | None
    status: State
    createdAt: str
    updatedAt: str
    message: str = ""


class MarketReceipt(MarketOperation):
    fingerprint: str
    before: MarketInstallation | None = None
    requestedRef: str | None = None
    requestedSha: str | None = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class MarketOperations:
    """保存受理状态，只允许一个市场操作同时运行。"""

    def __init__(self, core: CoreDashboard) -> None:
        self.core = core
        self.task: asyncio.Task[None] | None = None
        self.current: str | None = None

    @property
    def directory(self) -> Path:
        return self.core.config.data_dir / "dashboard/market-operations"

    def save(self, receipt: MarketReceipt) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{receipt.id}.json"
        receipt.updatedAt = _now()
        pending = path.with_suffix(".tmp")
        pending.write_bytes(json_bytes(receipt.model_dump(mode="json")))
        pending.replace(path)

    def read(self, id: UUID) -> MarketReceipt | None:
        path = self.directory / f"{id.hex}.json"
        try:
            record = MarketReceipt.model_validate_json(path.read_bytes())
            if UUID(record.id) != id:
                raise ValueError("Receipt ID does not match its file name.")
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            logger.warning("[WebUI] Cannot read market receipt {}: {}", id, type(exc).__name__)
            raise ApiError(503, "市场操作回执无法读取，请检查 Core 日志") from exc
        if record.status in ("queued", "running") and id.hex != self.current:
            record.status = "needs_reconciliation"
            current = self.installation(record.entryId)
            if record.action == "remove" and record.before and current is None:
                record.status = "succeeded"
            if current and current.status == "loaded" and record.requestedSha == current.sha:
                record.status = "succeeded"
            record.message = "已核对安装记录" if record.status == "succeeded" else "Core 重启，请核对市场与安装状态"
        return record

    def installation(self, key: str | None) -> MarketInstallation | None:
        if key is None:
            return None
        return next((item for item in installations(self.core) if item.id == key), None)

    async def _run(self, receipt: MarketReceipt) -> None:
        from muika.plugin.manager import get_plugin_manager
        from muika.plugin.market.install import install, read_index, remove

        try:
            receipt.status = "running"
            self.save(receipt)
            if receipt.action == "refresh":
                _, cached = await read_index()
                receipt.message = "当前使用缓存索引" if cached else "索引已刷新"
            elif receipt.action == "remove" and receipt.entryId:
                receipt.message = await remove(receipt.entryId, get_plugin_manager())
            elif receipt.entryId:
                receipt.message = await install(
                    receipt.entryId,
                    get_plugin_manager(),
                    update=receipt.action == "update",
                )
            receipt.status = "succeeded"
            active = self.installation(receipt.entryId)
            receipt.requestedRef = active.ref if active else None
            receipt.requestedSha = active.sha if active else None
        except asyncio.CancelledError:
            receipt.status, receipt.message = "needs_reconciliation", "操作中断，请核对安装状态"
            raise
        except Exception as exc:
            logger.warning("WebUI market operation {} ({}) failed: {}", receipt.id, receipt.action, type(exc).__name__)
            receipt.status, receipt.message = "failed", "市场操作未完成，请核对索引与安装状态"
        finally:
            self.current = None
            self.save(receipt)

    def submit(self, key: str | None, action: Action, item: str | None, ctx: Context) -> MarketOperation:
        try:
            id = UUID(key or "")
        except ValueError as error:
            raise ApiError(400, "市场操作需要有效的幂等键") from error
        if item and item.rsplit("/", 1)[-1] in (".", ".."):
            raise ApiError(422, "插件 ID 无效")
        signature = hashlib.sha256(json_bytes({"action": action, "id": item})).hexdigest()
        prior = self.read(id)
        if prior:
            if signature != prior.fingerprint:
                raise ApiError(409, "同一操作 ID 已用于不同请求")
            return operation_view(prior)
        if self.current is not None:
            raise ApiError(429, "另一个市场操作正在进行", headers={"Retry-After": "1"})
        before = self.installation(item)
        if action == "install" and before:
            raise ApiError(409, "此插件已安装")
        now = _now()
        receipt = MarketReceipt(
            id=id.hex,
            nodeId=self.core.node_id(),
            action=action,
            entryId=item,
            status="queued",
            createdAt=now,
            updatedAt=now,
            fingerprint=signature,
            before=before,
        )
        self.save(receipt)
        self.current = id.hex
        self.task = asyncio.create_task(self._run(receipt))
        return operation_view(receipt)

    async def close(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


def operation_view(record: MarketReceipt) -> MarketOperation:
    return MarketOperation.model_validate(
        {**record.model_dump(include=set(MarketOperation.model_fields)), "id": str(UUID(record.id))}
    )


def accepted_operation(record: MarketOperation) -> Result[MarketOperation]:
    return Result(record)


def installations(core: CoreDashboard) -> list[MarketInstallation]:
    from muika.plugin.loader import get_plugins
    from muika.plugin.market.catalog import MarketError
    from muika.plugin.market.install import cached_index, read_installations

    entries = cached_index()
    try:
        records = read_installations()
    except MarketError as exc:
        logger.warning("[WebUI] Cannot read market installations: {}", type(exc.__cause__ or exc).__name__)
        raise ApiError(503, "本机插件安装记录无法读取，请检查 Core 日志") from exc
    plugins = {Path(plugin.module.__file__).resolve() for plugin in get_plugins().values() if plugin.module.__file__}
    rows = []
    for key, record in records.items():
        entry = entries.get(key)
        path = (Path(core.config.plugins_dir) / record.filename).resolve()
        status: Literal["loaded", "unloaded", "missing"] = (
            "loaded" if path in plugins else "unloaded" if path.is_file() else "missing"
        )
        rows.append(
            MarketInstallation(
                id=key,
                repository=record.repository,
                ref=record.ref,
                sha=record.sha,
                filename=record.filename,
                status=status,
                withdrawn=entry.withdrawn if entry else None,
            )
        )
    return rows


def read_catalog(core: CoreDashboard) -> MarketCatalog:
    from muika.plugin.market.install import cached_index

    entries = [
        MarketEntry.model_validate(asdict(entry))
        for entry in cached_index().values()
        if entry.kind == "plugin" and not entry.withdrawn
    ]
    return MarketCatalog(target=core.target(), entries=entries, installed=installations(core))


@declare_operation(routes, "market.catalog", "GET", "/market", Empty, Empty, MarketCatalog)
async def market_catalog(ctx: Context, _params: Empty, _body: Empty) -> Result[MarketCatalog]:
    try:
        return Result(await asyncio.to_thread(read_catalog, ctx.require_core()))
    except ValidationError as exc:
        logger.warning("[WebUI] Market catalogue does not match its response schema.")
        raise ApiError(503, "插件市场数据无效，请检查 Core 日志") from exc


@declare_operation(
    routes,
    "market.refresh",
    "POST",
    "/market/refreshes",
    Empty,
    Empty,
    MarketOperation,
    status=202,
    idempotent=True,
)
async def market_refresh(ctx: Context, _params: Empty, _body: Empty) -> Result[MarketOperation]:
    return accepted_operation(
        ctx.require_core().market.submit(ctx.headers.get("Idempotency-Key"), "refresh", None, ctx)
    )


@declare_operation(
    routes,
    "market.submit",
    "POST",
    "/market/operations",
    Empty,
    MarketOperationRequest,
    MarketOperation,
    status=202,
    idempotent=True,
)
async def market_submit(ctx: Context, _params: Empty, body: MarketOperationRequest) -> Result[MarketOperation]:
    return accepted_operation(
        ctx.require_core().market.submit(ctx.headers.get("Idempotency-Key"), body.action, body.id, ctx)
    )


@declare_operation(
    routes,
    "market.operation",
    "GET",
    "/market/operations/{id}",
    MarketOperationQuery,
    Empty,
    MarketOperation,
)
async def market_operation(ctx: Context, params: MarketOperationQuery, _body: Empty) -> Result[MarketOperation]:
    core = ctx.require_core()
    if params.nodeId != core.node_id():
        raise ApiError(503, "原 Core 当前不可用，结果待核对")
    record = core.market.read(params.id)
    if record is None:
        raise ApiError(404, "市场操作不存在")
    return Result(operation_view(record))
