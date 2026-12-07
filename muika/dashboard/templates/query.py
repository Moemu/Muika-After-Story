"""模板目录、源码与用户模板文件。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, cast

from jinja2 import Environment, FileSystemLoader, TemplateNotFound, TemplateSyntaxError
from jinja2.loaders import split_template_path
from pydantic import JsonValue

from muika.config import atomic_write_text
from muika.template.loader import SEARCH_PATH

from ..contract import JSON_LIMIT, ApiError
from .views import (
    TemplateCatalog,
    TemplateDataField,
    TemplateDataSchema,
    TemplateSource,
)

if TYPE_CHECKING:
    from ..core import CoreDashboard

_NAME = re.compile(r"^[\w.-]+\.(?:jinja2|j2)$")


def user_template_dir() -> Path:
    """用户模板目录，即加载器的第一搜索路径。"""
    return Path(SEARCH_PATH[0])


def with_template_suffix(name: str) -> str:
    """补全 Jinja 模板后缀。"""
    return name if name.endswith((".jinja2", ".j2")) else name + ".jinja2"


def list_persona_templates(core: CoreDashboard) -> TemplateCatalog:
    """列出内置与用户模板，并标注可写来源。"""
    templates: dict[str, str] = {}
    for index, folder in enumerate(SEARCH_PATH):
        for name in FileSystemLoader(folder).list_templates():
            if name.endswith((".j2", ".jinja2")):
                templates.setdefault(name, "local" if index == 0 else "builtin")
    return TemplateCatalog.model_validate(
        {
            "target": core.target(),
            "persona": with_template_suffix(core.config.persona_template),
            "agent": with_template_suffix(core.config.agent_template) if core.config.enable_agent else "",
            "templates": [
                {"name": name, "source": source, "editable": source == "local"}
                for name, source in sorted(templates.items())
            ],
        }
    )


def read_template_source(name: str) -> TemplateSource:
    """按加载器搜索顺序读取模板源码。"""
    if not name or len(name) > 512 or not name.endswith((".j2", ".jinja2")):
        raise ApiError(400, "模板名称无效")
    try:
        parts = split_template_path(name)
    except TemplateNotFound as exc:
        raise ApiError(404, "找不到模板") from exc
    for folder in SEARCH_PATH:
        root = Path(folder).resolve()
        file = root.joinpath(*parts).resolve()
        if file.is_relative_to(root) and file.is_file():
            with file.open("rb") as source:
                data = source.read(JSON_LIMIT + 1)
            if len(data) > JSON_LIMIT:
                raise ApiError(413, "模板源码超过大小上限")
            return TemplateSource(text=data.decode("utf-8"))
    raise ApiError(404, "找不到模板")


def user_template_path(name: str) -> Path:
    """校验用户模板名并返回目标路径。"""
    if not _NAME.fullmatch(name) or ".." in name:
        raise ApiError(422, "用户模板名称须为 .jinja2 或 .j2 文件的简单文件名")
    path = (user_template_dir() / name).resolve()
    if not path.is_relative_to(user_template_dir().resolve()):
        raise ApiError(422, "用户模板路径无效")
    return path


def validate_user_source(source: str) -> None:
    """只做 Jinja2 语法校验，不渲染、不执行。"""
    if len(source.encode()) > JSON_LIMIT:
        raise ApiError(413, "模板源码超过大小上限")
    try:
        Environment().parse(source)
    except TemplateSyntaxError as exc:
        raise ApiError(422, f"模板语法错误：第 {exc.lineno} 行 {exc.message}") from exc


def write_user_template(name: str, source: str, *, create: bool) -> TemplateSource:
    """新建或保存用户模板；内置模板永不覆盖。"""
    path = user_template_path(name)
    if create and path.exists():
        raise ApiError(409, "模板已存在")
    if not create and not path.is_file():
        raise ApiError(404, "用户模板不存在")
    validate_user_source(source)
    atomic_write_text(path, source)
    return TemplateSource(text=source)


def delete_user_template(core: CoreDashboard, name: str) -> None:
    """删除未被当前人格或 Agent 使用的用户模板。"""
    path = user_template_path(name)
    if not path.is_file():
        raise ApiError(404, "用户模板不存在")
    used = {with_template_suffix(core.config.persona_template)}
    if core.config.enable_agent:
        used.add(with_template_suffix(core.config.agent_template))
    if name in used:
        raise ApiError(409, "模板仍在使用，请先切换")
    path.unlink()


def _nested_value(value: object, path: str) -> object:
    current = value
    for part in path.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def template_data_schema() -> TemplateDataSchema:
    """从 PromptTemplatesData 的字段声明生成模板数据说明与示例。"""
    from muika.core.state import MuikaState
    from muika.template.model import PromptTemplatesData

    state = MuikaState()
    data = PromptTemplatesData(event_type="user_message", state=state)
    example = data.model_dump(mode="json", exclude={"state": {"memory", "nodes"}})
    example["state"]["mood"] = state.mood
    fields = [
        ("event_type", "string", "事件类型：user_message、session_bootstrap 等。"),
        ("is_chat", "boolean", "是否为对话模式。"),
        ("enable_agent", "boolean", "是否允许行动半身执行任务。"),
        ("action_permission", "string", "行动权限：read_only、write、self_modify。"),
        ("is_first_session", "boolean", "是否为本轮首次对话。"),
        ("is_expand_topic", "boolean", "是否为主动展开话题。"),
        ("heartbeat_intensity", "string", "内心独白强度：off、low、medium、high。"),
        ("memory_context", "string | null", "记忆上下文，可能为空。"),
        ("recent_intentions", "string | null", "最近的意图或持续状态。"),
        ("lonely_desc", "string | null", "由 state.loneliness 派生的陪伴描述。"),
        ("focus_desc", "string | null", "由 state.attention 派生的专注描述。"),
        ("boredom_desc", "string | null", "由 state.boredom 派生的无聊描述。"),
        ("current_time", "string", "当前时间，格式 YYYY-MM-DD HH:MM:SS。"),
        ("time_tone_hint", "string | null", "时间语气提示。"),
        ("absence_bucket", "string | null", "离开时长的分桶。"),
        ("last_user_message_time", "string | null", "最近一条玩家消息的时间。"),
        ("adapters_info", "string | null", "适配器信息。"),
        ("version", "string", "MAS 版本。"),
        ("state.attention", "number", "专注度 0..1。"),
        ("state.loneliness", "number", "陪伴需求 0..1。"),
        ("state.curiosity", "number", "探索欲 0..1。"),
        ("state.boredom", "number", "无聊程度 0..1。"),
        ("state.mood", "string", "由孤独感和无聊感派生的情绪：calm、bored、lonely。"),
        ("state.last_interaction", "string", "最近一次交流时间（ISO 8601）。"),
        ("state.last_proactive_at", "string | null", "最近一次主动发言时间。"),
        (
            "state.active_topic",
            "object | null",
            "当前活跃话题；含 topic_id、topic_seed、topic_type、started_at、user_engaged。",
        ),
    ]
    defaults = {
        "is_chat": False,
        "enable_agent": True,
        "action_permission": "write",
        "is_first_session": False,
        "is_expand_topic": False,
        "heartbeat_intensity": "off",
    }
    rows = []
    for path, type_name, description in fields:
        value = _nested_value(example, path)
        if value is None and path in defaults:
            value = defaults[path]
        rows.append(
            TemplateDataField(
                path=path,
                type=type_name,
                default=cast(JsonValue, value),
                description=description,
                readonly=path in ("state.mood", "state.last_interaction"),
            )
        )
    return TemplateDataSchema(fields=rows, example=example)
