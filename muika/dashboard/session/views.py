"""会话分页与附件视图。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from ..contract import AttachmentPermit, Input


class SessionFile(BaseModel):
    type: Literal["image", "audio", "video", "file"]
    mime: str | None


class SessionMessage(BaseModel):
    id: int
    role: Literal["user", "muika"]
    content: str
    time: str
    attachments: list[SessionFile]


class SessionPage(BaseModel):
    """按时间排序的一页会话。before 可配合 scope 继续读取。"""

    scope: str
    startedAt: str
    summary: str
    before: int | None
    messages: list[SessionMessage]


class SessionQuery(Input):
    before: int | None = Field(None, ge=1)
    scope: str | None = None


class AttachmentQuery(Input):
    recordId: int = Field(ge=1)
    index: int = Field(ge=0)
    scope: str = Field(min_length=1, max_length=120)


__all__ = ["AttachmentPermit", "AttachmentQuery", "SessionFile", "SessionMessage", "SessionPage", "SessionQuery"]
