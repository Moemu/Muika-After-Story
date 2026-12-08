"""日记目录和已授权正文。"""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from muika.llm.utils.thought_processor import public_text

from .contract import (
    ApiError,
    Context,
    Empty,
    Input,
    Operations,
    Result,
    declare_operation,
    timestamp,
)

if TYPE_CHECKING:
    from muika.core.memory.models import Diary

routes = Operations()


class DiaryEntry(BaseModel):
    id: int
    day: str
    createdAt: str


class DiaryView(DiaryEntry):
    content: str


class DiaryList(BaseModel):
    items: list[DiaryEntry]


class DiaryId(Input):
    id: int = Field(ge=1)


def _entry(diary: Diary) -> DiaryEntry:
    return DiaryEntry(id=diary.id, day=diary.day.isoformat(), createdAt=timestamp(diary.created_at))


@declare_operation(routes, "diaries.list", "GET", "/diaries", Empty, Empty, DiaryList)
async def diaries_list(ctx: Context, _params: Empty, _body: Empty) -> Result[DiaryList]:
    diaries = await ctx.require_core().core.memory.recent_diaries(date.today(), record_activity=False)
    return Result(DiaryList(items=[_entry(diary) for diary in diaries]))


@declare_operation(routes, "diaries.get", "GET", "/diaries/{id}", DiaryId, Empty, DiaryView)
async def diaries_get(ctx: Context, params: DiaryId, _body: Empty) -> Result[DiaryView]:
    diary = await ctx.require_core().core.memory.visible_diary(params.id, date.today())
    if diary is None:
        raise ApiError(404, "找不到这篇日记")
    return Result(DiaryView(**_entry(diary).model_dump(), content=public_text(diary.content)))
