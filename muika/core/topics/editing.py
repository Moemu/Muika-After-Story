"""话题库的查询、局部编辑、并发保护和审计。"""

from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Optional

import yaml

from muika.config import mas_config
from muika.core.self_mod import SelfModError
from muika.core.self_mod.manager import SelfModAction, get_self_mod_manager
from muika.core.self_mod.validators import validate_topics
from muika.utils.logger import logger

from . import store
from .manager import get_topic_manager


class TopicEditError(ValueError):
    """话题库操作被拒绝，消息可直接展示给调用方。"""


_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
"""id 必须以小写字母开头，仅含小写字母/数字/下划线，最长 64 字符。"""
_NAME_RE = re.compile(r"^[a-z_]{1,32}$")
_TAG_RE = re.compile(r"^[\w\-]{1,32}$")
_ENTRY_ID_RE = re.compile(r"^  - id: (.+?)\s*$", re.MULTILINE)
"""话题条目起始行（topics.yml 采用两空格缩进的统一格式）。"""

_YAML_RESERVED = frozenset({"yes", "no", "true", "false", "on", "off", "null", "none", "nan", "inf", "y", "n"})
"""YAML 会将其解释为布尔/空/数值的标量，作为纯字符串 id 使用时必须用引号包裹。"""

_SPAN_LOOKUP_ERROR = (
    "Topic {id!r} was found in the YAML data but its entry block cannot be located"
    " — the file may have been hand-edited with non-standard indentation."
    " Please undo the manual edit and use topic_* tools instead."
)
"""YAML 解析成功但行号定位失败时的统一报错文案。"""

_TOPICS_LOCK = asyncio.Lock()
"""话题库文件的进程内读写锁，防止并发的 topic_add / topic_update / topic_delete 互相覆盖。"""

_DISABLED_MSG = "Self-modification is disabled by configuration."


def _read_topics_text() -> str:
    """读取话题库原文。"""
    path = store.TOPICS_PATH if store.TOPICS_PATH.is_file() else store.BUILTIN_TOPICS_PATH
    return path.read_text(encoding="utf-8")


def _parse_topics(text: str) -> list[dict]:
    """解析话题条目列表；文件结构异常时拒绝继续。"""
    data = yaml.safe_load(text)
    if not isinstance(data, dict) or not isinstance(data.get("topics"), list):
        raise SelfModError("topics.yml is malformed; refusing to modify it until it is fixed.")
    return data["topics"]


def _entry_spans(text: str) -> list[tuple[str, int, int]]:
    """定位每个话题条目的文本区间（含到下一条目前为止的尾随空行）。

    :return: ``(topic_id, start, end)`` 列表
    """
    matches = list(_ENTRY_ID_RE.finditer(text))
    spans = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        raw_id = m.group(1).strip().strip('"')
        spans.append((raw_id, m.start(), end))
    return spans


def _yaml_scalar(text: str) -> str:
    """返回 YAML 标量表示：安全时用 plain 风格，否则用 JSON 双引号（合法 YAML）。"""
    stripped = text.strip()
    if stripped and "\n" not in stripped:
        try:
            if yaml.safe_load(stripped) == stripped:
                return stripped
        except yaml.YAMLError:
            pass
    return json.dumps(text, ensure_ascii=False)


def _format_entry(topic_id: str, category: str, concept: str, tags: list[str], cooldown_days: int) -> str:
    """按 topics.yml 统一格式生成单个话题条目的文本块。"""
    lines = [
        f"  - id: {_yaml_scalar(topic_id)}",
        f"    category: {category}",
        f"    concept: {_yaml_scalar(concept)}",
    ]
    if tags:
        lines.append("    tags:")
        lines.extend(f"      - {t}" for t in tags)
    lines.append(f"    cooldown_days: {int(cooldown_days)}")
    return "\n".join(lines) + "\n"


def _parse_tags(raw: str) -> list[str]:
    """把逗号/空格分隔的标签字符串解析并校验为列表。"""
    tags = [t.strip() for t in re.split(r"[,，\s]+", raw.strip()) if t.strip()]
    for tag in tags:
        if not _TAG_RE.match(tag):
            raise SelfModError(f"Invalid tag {tag!r}: only letters, digits, '_' and '-' are allowed (max 32 chars).")
    return tags


def _topic_field_error(category: str, concept: str, cooldown_days: int) -> str | None:
    """校验单条话题字段的最终状态，返回第一个错误的提示或 None。"""
    if not concept.strip():
        return "'concept' must not be empty."
    if not _NAME_RE.match(category):
        return f"Invalid category {category!r}: use lowercase letters and '_'."
    if not 1 <= int(cooldown_days) <= 365:
        return "cooldown_days must be between 1 and 365."
    return None


async def _apply_topics_change(new_text: str, reason: str, action: SelfModAction) -> str:
    """校验并写入用户话题库，随后刷新索引并记录审计。"""
    validate_topics(new_text)
    _atomic_write_topics(new_text)
    topic_manager = get_topic_manager()
    if topic_manager is not None:
        topic_manager.reload_store()
    await get_self_mod_manager().record_event(str(store.TOPICS_PATH), action, reason, source="self")
    logger.debug(f"[Topics] topics.yml updated: {reason[:80]}")
    return f"Topic library updated. Reason: {reason}"


def _atomic_write_topics(content: str) -> None:
    """先写临时文件再原子替换，避免半写状态。"""
    store.TOPICS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = store.TOPICS_PATH.parent / (store.TOPICS_PATH.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, store.TOPICS_PATH)


def _disabled_or_reason_missing(reason: str) -> Optional[str]:
    """公共门控检查，返回错误提示或 None。"""
    if not mas_config.can_self_modify:
        return _DISABLED_MSG
    if not reason or not reason.strip():
        return "A non-empty 'reason' is required: every change to your topic library is journaled."
    return None


async def list_topics(category: str = "", keyword: str = "", limit: int = 30) -> str:
    try:
        entries = _parse_topics(_read_topics_text())
    except SelfModError as e:
        raise TopicEditError(str(e))
    except Exception as e:
        logger.error(f"[Topics] Failed to read topic library: {e}")
        raise TopicEditError(f"Failed to read topic library: {e}")

    kw = keyword.strip().lower()
    lines = []
    for entry in entries:
        if category.strip() and entry.get("category") != category.strip():
            continue
        if kw:
            haystack = " ".join(
                [str(entry.get("id", "")), str(entry.get("concept", "")), " ".join(entry.get("tags") or [])]
            ).lower()
            if kw not in haystack:
                continue
        lines.append(f"- {entry.get('id')} [{entry.get('category')}] {str(entry.get('concept', ''))[:90]}")
        if len(lines) >= max(1, limit):
            break

    if not lines:
        return f"Topic library has {len(entries)} topics, but none match the filter."
    return f"Topic library: {len(entries)} topics total, showing {len(lines)}.\n" + "\n".join(lines)


async def add_topic(
    id: str,
    category: str,
    concept: str,
    tags: str = "",
    cooldown_days: int = 14,
    reason: str = "",
) -> str:
    if gate := _disabled_or_reason_missing(reason):
        raise TopicEditError(gate)

    topic_id = id.strip()
    if not _ID_RE.match(topic_id):
        raise TopicEditError(
            f"Invalid id {topic_id!r}: must start with a lowercase letter, then only letters/digits/'_' (1-64 chars)."
        )
    if topic_id.lower() in _YAML_RESERVED:
        raise TopicEditError(
            f"Invalid id {topic_id!r}: this word has a special meaning in YAML and cannot be used as a topic id."
        )
    if error := _topic_field_error(category.strip(), concept, cooldown_days):
        raise TopicEditError(error)
    try:
        tag_list = _parse_tags(tags)
    except SelfModError as e:
        raise TopicEditError(str(e))

    async with _TOPICS_LOCK:
        try:
            text = _read_topics_text()
            entries = _parse_topics(text)
        except SelfModError as e:
            raise TopicEditError(str(e))
        except Exception as e:
            logger.error(f"[Topics] Failed to read topic library: {e}")
            raise TopicEditError(f"Failed to read topic library: {e}")

        if any(entry.get("id") == topic_id for entry in entries):
            raise TopicEditError(
                f"Topic id {topic_id!r} already exists. Choose another id, or use topic_update to change it."
            )

        block = _format_entry(topic_id, category.strip(), concept.strip(), tag_list, cooldown_days)
        new_text = text.rstrip("\n") + "\n\n" + block

        try:
            await _apply_topics_change(new_text, reason.strip(), "topic_add")
        except SelfModError as e:
            raise TopicEditError(f"The new topic was rejected: {e}")

    logger.debug(f"[Topics] Added topic {topic_id!r}")
    return (
        f"Topic added to the library (now {len(entries) + 1} topics total). It is already available "
        f"for proactive conversations.\n{block.rstrip()}"
    )


async def update_topic(
    id: str,
    concept: str = "",
    category: str = "",
    tags: str = "",
    cooldown_days: Optional[int] = None,
    reason: str = "",
) -> str:
    if gate := _disabled_or_reason_missing(reason):
        raise TopicEditError(gate)

    topic_id = id.strip()
    async with _TOPICS_LOCK:
        try:
            text = _read_topics_text()
            entries = _parse_topics(text)
        except SelfModError as e:
            raise TopicEditError(str(e))
        except Exception as e:
            logger.error(f"[Topics] Failed to read topic library: {e}")
            raise TopicEditError(f"Failed to read topic library: {e}")

        current = next((e for e in entries if e.get("id") == topic_id), None)
        if current is None:
            raise TopicEditError(f"Topic {topic_id!r} not found. Use topic_list to see available ids.")

        new_concept = concept.strip() or str(current.get("concept", ""))
        new_category = (category.strip() or str(current.get("category", "misc"))).lower()
        new_cooldown = cooldown_days if cooldown_days is not None else int(current.get("cooldown_days", 7))
        if error := _topic_field_error(new_category, new_concept, new_cooldown):
            raise TopicEditError(error)
        try:
            new_tags = _parse_tags(tags) if tags.strip() else list(current.get("tags") or [])
        except SelfModError as e:
            raise TopicEditError(str(e))

        spans_dict = dict((tid, (start, end)) for tid, start, end in _entry_spans(text))
        if topic_id not in spans_dict:
            raise TopicEditError(_SPAN_LOOKUP_ERROR.format(id=topic_id))
        start, end = spans_dict[topic_id]
        block = _format_entry(topic_id, new_category, new_concept, new_tags, new_cooldown)
        separator = "\n" if end < len(text) else ""
        new_text = text[:start] + block + separator + text[end:]

        try:
            await _apply_topics_change(new_text, reason.strip(), "topic_update")
        except SelfModError as e:
            raise TopicEditError(f"The change was rejected: {e}")

    logger.debug(f"[Topics] Updated topic {topic_id!r}")
    return f"Topic {topic_id!r} updated. The new version is already active.\n{block.rstrip()}"


async def delete_topic(id: str, reason: str = "") -> str:
    if gate := _disabled_or_reason_missing(reason):
        raise TopicEditError(gate)

    topic_id = id.strip()
    async with _TOPICS_LOCK:
        try:
            text = _read_topics_text()
            entries = _parse_topics(text)
        except SelfModError as e:
            raise TopicEditError(str(e))
        except Exception as e:
            logger.error(f"[Topics] Failed to read topic library: {e}")
            raise TopicEditError(f"Failed to read topic library: {e}")

        if not any(e.get("id") == topic_id for e in entries):
            raise TopicEditError(f"Topic {topic_id!r} not found. Use topic_list to see available ids.")

        spans_dict = dict((tid, (start, end)) for tid, start, end in _entry_spans(text))
        if topic_id not in spans_dict:
            raise TopicEditError(_SPAN_LOOKUP_ERROR.format(id=topic_id))
        start, end = spans_dict[topic_id]
        new_text = (text[:start] + text[end:]).rstrip("\n") + "\n"

        try:
            await _apply_topics_change(new_text, reason.strip(), "topic_delete")
        except SelfModError as e:
            raise TopicEditError(f"The deletion was rejected: {e}")

    logger.debug(f"[Topics] Deleted topic {topic_id!r}")
    return f"Topic {topic_id!r} removed from the library ({len(entries) - 1} topics remaining)."
