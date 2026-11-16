"""话题库工具的参数、注册与错误转换。"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field

from muika.core.topics import editing
from muika.llm.utils.tools import ToolError
from muika.plugin.func_call import on_function_call


class TopicListParams(BaseModel):
    category: str = Field(
        "",
        description="Filter by category, e.g. relationship / philosophy / trivia / story / meta. Empty = all.",
    )
    keyword: str = Field("", description="Substring to search for in id / concept / tags.")
    limit: int = Field(30, description="Max number of entries to return.")


@on_function_call(
    "List topic seeds in Muika's topic library, optionally filtered by category or keyword. "
    "Use this to see what topics she already has before adding or changing one.",
    params=TopicListParams,
)
async def topic_list(category: str = "", keyword: str = "", limit: int = 30) -> str:
    try:
        return await editing.list_topics(category=category, keyword=keyword, limit=limit)
    except editing.TopicEditError as exc:
        return ToolError(str(exc))


class TopicAddParams(BaseModel):
    id: str = Field(..., description="Unique snake_case id, e.g. 'octopus_three_hearts'. Lowercase letters/digits/_.")
    category: str = Field(
        ..., description="Lowercase category, e.g. relationship / philosophy / trivia / story / meta."
    )
    concept: str = Field(..., description="The topic seed itself — one evocative sentence Muika can grow into a topic.")
    tags: str = Field("", description="Comma-separated tags, e.g. 'nature,curiosity'.")
    cooldown_days: int = Field(14, description="Days before this topic may be used again (1-365).")
    reason: str = Field(..., description="Why Muika wants this topic. Written into her self-modification journal.")


@on_function_call(
    "Add ONE new topic seed to Muika's topic library. Only provide the fields; the library file itself "
    "is maintained by the system, so nothing else can be damaged. Check existing topics with topic_list "
    "first to avoid duplicates.",
    params=TopicAddParams,
)
async def topic_add(
    id: str,
    category: str,
    concept: str,
    tags: str = "",
    cooldown_days: int = 14,
    reason: str = "",
) -> str:
    try:
        return await editing.add_topic(
            id=id, category=category, concept=concept, tags=tags, cooldown_days=cooldown_days, reason=reason
        )
    except editing.TopicEditError as exc:
        return ToolError(str(exc))


class TopicUpdateParams(BaseModel):
    id: str = Field(..., description="The id of the topic to change.")
    concept: str = Field("", description="New concept text. Empty = keep the current one.")
    category: str = Field("", description="New category. Empty = keep the current one.")
    tags: str = Field("", description="New comma-separated tags. Empty = keep the current ones.")
    cooldown_days: Optional[int] = Field(None, description="New cooldown in days. Omit = keep the current one.")
    reason: str = Field(..., description="Why Muika wants this change. Written into her self-modification journal.")


@on_function_call(
    "Change ONE existing topic seed in Muika's topic library (its concept, category, tags or cooldown). "
    "Only the given fields are replaced; everything else stays untouched.",
    params=TopicUpdateParams,
)
async def topic_update(
    id: str,
    concept: str = "",
    category: str = "",
    tags: str = "",
    cooldown_days: Optional[int] = None,
    reason: str = "",
) -> str:
    try:
        return await editing.update_topic(
            id=id, concept=concept, category=category, tags=tags, cooldown_days=cooldown_days, reason=reason
        )
    except editing.TopicEditError as exc:
        return ToolError(str(exc))


class TopicDeleteParams(BaseModel):
    id: str = Field(..., description="The id of the topic to remove.")
    reason: str = Field(..., description="Why Muika wants to remove it. Written into her self-modification journal.")


@on_function_call(
    "Remove ONE topic seed from Muika's topic library. If she changes her mind later, "
    "she can simply topic_add it again.",
    params=TopicDeleteParams,
)
async def topic_delete(id: str, reason: str = "") -> str:
    try:
        return await editing.delete_topic(id=id, reason=reason)
    except editing.TopicEditError as exc:
        return ToolError(str(exc))
