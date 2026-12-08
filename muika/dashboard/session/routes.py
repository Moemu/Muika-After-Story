"""会话与附件资源的 HTTP 声明。"""

from __future__ import annotations

import asyncio
import hashlib
import re
from pathlib import Path

from aiohttp import web

from ..contract import ApiError, Context, Empty, Operations, Result, declare_operation
from ..files import attachment_file_response, resolve_attachment
from .query import find_session_attachment, read_session_page
from .views import AttachmentPermit, AttachmentQuery, SessionPage, SessionQuery

routes = Operations()


@declare_operation(routes, "session.page", "GET", "/session", SessionQuery, Empty, SessionPage)
async def session_page(ctx: Context, params: SessionQuery, _body: Empty) -> Result[SessionPage]:
    if params.before is not None and params.scope is None:
        raise ApiError(422, "分页需要当前会话作用域")
    return Result(await read_session_page(ctx.require_core(), params, ctx.instance))


@declare_operation(
    routes,
    "session.download",
    "GET",
    "/session/attachments/{recordId}/{index}",
    AttachmentQuery,
    Empty,
    AttachmentPermit,
    binary=True,
)
async def session_download(
    ctx: Context, params: AttachmentQuery, _body: Empty
) -> Result[AttachmentPermit | web.StreamResponse]:
    core = ctx.require_core()
    item = await find_session_attachment(core, params, ctx.instance)
    root = core.config.data_dir / "memory_resources"
    original = Path(item.path or "")
    chat_root = core.config.data_dir / "chat_attachments"
    if original.resolve().is_relative_to(chat_root.resolve()):
        root = chat_root
    if ctx.local_service:
        return Result(attachment_file_response(root, original, str(params.recordId), str(params.index), item.mimetype))
    match = re.fullmatch(r"/attachments/([a-f0-9]{64})", item.url or "")
    if match:
        return Result(AttachmentPermit(sha=match[1], mime=item.mimetype))
    file = resolve_attachment(root, original)
    digest = await asyncio.to_thread(lambda: hashlib.sha256(file.read_bytes()).hexdigest())
    return Result(AttachmentPermit(sha=digest, mime=item.mimetype))
