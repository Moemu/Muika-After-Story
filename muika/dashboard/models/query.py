"""模型配置的读取、校验与写入。"""

from __future__ import annotations

import re
from io import StringIO
from urllib.parse import urlsplit
from uuid import uuid4

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.error import YAMLError

from muika.config import atomic_write_text
from muika.llm._config import ModelConfig

from ..contract import ApiError, Context
from .views import (
    ModelFields,
    ModelPatch,
    ModelReference,
    ModelSelection,
    ModelView,
    ReferenceKind,
)

_PRIVATE_FIELDS = {"api_key", "default", "extra_body", "incremental_output", "modalities", "audio"}


def model_view(id: str, model: dict, title: object) -> ModelView:
    """把模型配置投影为公开视图。"""
    fields = {key: value for key, value in model.items() if key in ModelFields.model_fields}
    host = urlsplit(fields.get("api_host") or "")
    fields["api_host"] = host._replace(netloc=host.netloc.rsplit("@", 1)[-1], query="", fragment="").geturl()
    return ModelView(id=id, name=str(title or id), hasSecret=bool(model.get("api_key")), **fields)


def model_references(ctx: Context, preferred: str, default: str) -> list[ModelReference]:
    """列出运行与启动配置中引用模型的角色。"""
    core = ctx.require_core()
    refs = [ModelReference(kind="preferred", id=preferred), ModelReference(kind="default", id=default)]
    roles: tuple[tuple[ReferenceKind, str], ...] = (
        ("agent", "agent_model"),
        ("summary", "session_summarize_model"),
        ("review", "code_review_model"),
    )
    for kind, field in roles:
        for id in core.model_references(field):
            refs.append(ModelReference(kind=kind, id=id))
    return refs


def read_models_document(ctx: Context) -> tuple[YAML, CommentedMap]:
    """读取保留注释的模型文档。"""
    parser = YAML()
    parser.preserve_quotes = True
    try:
        text = ctx.require_core().models_path.read_text(encoding="utf-8")
        document = parser.load(text)
    except (OSError, YAMLError) as exc:
        raise ApiError(422, "无法读取模型配置") from exc
    if not isinstance(document, CommentedMap) or not document:
        raise ApiError(422, "模型配置应包含至少一个模型")
    return parser, document


def model_selection(ctx: Context, values: dict) -> ModelSelection:
    """返回运行首选与启动默认模型。"""
    configured = next(
        (key for key in reversed(values) if values[key].get("default", False)),
        next(iter(values)),
    )
    preferred = ctx.require_core().model_manager.preferred_name
    return ModelSelection(preferred=preferred if preferred and preferred in values else configured, default=configured)


def write_models_document(ctx: Context, parser: YAML, document: CommentedMap) -> dict[str, ModelConfig]:
    """写回模型文档并重载运行配置。"""
    core = ctx.require_core()
    buffer = StringIO()
    parser.dump(document, buffer)
    text = buffer.getvalue()
    try:
        configs = {name: ModelConfig.model_validate(value) for name, value in yaml.safe_load(text).items()}
    except (KeyError, ValueError, ImportError, yaml.YAMLError) as exc:
        raise ApiError(422, "无法载入候选模型，请核对提供方和配置") from exc
    atomic_write_text(core.models_path, text)
    core.model_manager.reload_configs()
    return configs


def merge_model_patch(source: dict, patch: ModelPatch) -> dict:
    """保留旧配置中未提交的字段，并单独应用密钥指令。"""
    result = {**source, **patch.model_dump(exclude_unset=True, exclude={"secret"})}
    if patch.secret.action == "replace":
        result["api_key"] = patch.secret.value
    elif patch.secret.action == "clear":
        result["api_key"] = ""
    if "max_tokens" in patch.model_fields_set and result["max_tokens"] < 1:
        raise ApiError(422, "输出上限至少为 1")
    if result.get("max_tokens", 4096) > result.get("context_window", 131072):
        raise ApiError(422, "输出上限不能超过上下文窗口")
    if "api_host" in patch.model_fields_set and result["api_host"]:
        url = urlsplit(result["api_host"])
        if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password:
            raise ApiError(422, "请填写有效的 HTTP 或 HTTPS 服务地址")
    return result


def check_name(values: dict[str, dict], id: str, name: str) -> None:
    """拒绝空名称或与同文件其他模型重名。"""
    if not name.strip():
        raise ApiError(422, "模型配置名称不能为空")
    if any(key != id and name == value.get("name", key) for key, value in values.items()):
        raise ApiError(409, "模型配置名称已存在")


def new_model_id(name: str, values: dict) -> str:
    """优先使用合法名称作为 ID，否则生成随机 ID。"""
    key = name.strip()
    if re.fullmatch(r"[\w.-]{1,80}", key) and key not in ("preferred", "default", ".", "..") and key not in values:
        return key
    return uuid4().hex
