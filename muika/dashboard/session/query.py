"""会话记录查询与附件定位。"""

from __future__ import annotations

import hashlib
from functools import cache
from typing import TYPE_CHECKING

from pydantic import TypeAdapter
from sqlalchemy import select

from muika.database.crud import experience_from_row
from muika.database.orm_models import ExperienceORM
from muika.llm.utils.thought_processor import public_text

from ..contract import JSON_LIMIT, ApiError, core_changed_error, json_bytes, timestamp
from .views import AttachmentQuery, SessionPage, SessionQuery

if TYPE_CHECKING:
    from muika.ipc.sync_models import Attachment

    from ..core import CoreDashboard

VISIBLE_ROLES = ("user", "muika")


@cache
def attachment_adapter() -> TypeAdapter[list[Attachment]]:
    from muika.ipc.sync_models import Attachment

    return TypeAdapter(list[Attachment])


def session_scope(core: CoreDashboard, instance: str) -> str:
    """为当前 Core 实例和会话生成不透明作用域。"""
    return hashlib.sha256(f"{instance}:{core.core.memory.session.session_id}".encode()).hexdigest()


async def read_session_page(core: CoreDashboard, params: SessionQuery, instance: str) -> SessionPage:
    """读取一页可见会话。"""
    scope = session_scope(core, instance)
    session = core.core.memory.session
    where = (ExperienceORM.session_id == session.session_id, ExperienceORM.kind.in_(VISIBLE_ROLES))
    query = select(ExperienceORM).where(*where)
    if params.before is not None:
        if params.scope != scope:
            raise core_changed_error()
        query = query.where(ExperienceORM.id < params.before)
    async with core.database_session() as db:
        rows = (await db.scalars(query.order_by(ExperienceORM.id.desc()).limit(51))).all()
    messages: list[dict[str, object]] = []
    size = 0
    for row in rows[:50]:
        item = experience_from_row(row)
        content = public_text(item.content) if item.kind == "muika" else item.content
        record: dict[str, object] = {
            "id": item.id,
            "role": item.kind,
            "content": content,
            "time": timestamp(item.occurred_at),
            "attachments": [
                {"type": a.type, "mime": a.mimetype} for a in attachment_adapter().validate_json(row.resources)
            ],
        }
        record_size = len(json_bytes(record)) + 1
        if record_size > JSON_LIMIT - 2048 and not messages:
            raise ApiError(413, "单条会话记录超过大小上限")
        if size + record_size > JSON_LIMIT - 2048:
            break
        messages.append(record)
        size += record_size
    before = rows[len(messages) - 1].id if len(rows) > len(messages) and messages else None
    return SessionPage.model_validate(
        {
            "scope": scope,
            "startedAt": timestamp(session.started_at),
            "summary": public_text(core.core.memory.snapshot.latest_dialogue_summary or ""),
            "before": before,
            "messages": list(reversed(messages)),
        }
    )


async def find_session_attachment(core: CoreDashboard, params: AttachmentQuery, instance: str) -> Attachment:
    """定位当前会话中可见记录的附件。"""
    scope = session_scope(core, instance)
    if params.scope != scope:
        raise core_changed_error()
    async with core.database_session() as db:
        row = await db.get(ExperienceORM, params.recordId)
    if row is None or row.session_id != core.core.memory.session.session_id or row.kind not in VISIBLE_ROLES:
        raise ApiError(404, "附件不属于当前会话")
    files = attachment_adapter().validate_json(row.resources)
    if params.index >= len(files):
        raise ApiError(404, "附件不可用")
    return files[params.index]
