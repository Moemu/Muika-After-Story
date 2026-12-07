"""已安装插件的公开配置和启用状态。"""

from __future__ import annotations

from dataclasses import dataclass
from types import UnionType
from typing import TYPE_CHECKING, Literal, Union, get_args, get_origin

from pydantic import BaseModel, SecretBytes, SecretStr, ValidationError
from pydantic_settings import BaseSettings

from muika.config import atomic_write_text

from .capabilities import Capability
from .contract import (
    ApiError,
    Context,
    Empty,
    Input,
    Operations,
    Result,
    declare_operation,
)
from .models.views import ClearSecret, KeepSecret, ReplaceSecret
from .settings import edit_env, env_path, env_text, external_keys, source_values

if TYPE_CHECKING:
    from muika.plugin.models import PluginMetadata

routes = Operations()
PluginValue = str | float | int | bool
FieldKind = Literal["text", "password", "number", "select", "check"]


class PluginField(BaseModel):
    """表单可编辑字段，密钥值始终为空。"""

    key: str
    kind: FieldKind
    value: PluginValue
    options: list[str] | None = None


class ExtensionView(BaseModel):
    id: str
    name: str
    description: str
    usage: str
    homepage: str
    builtin: bool
    enabled: bool
    loaded: bool
    canConfigure: Capability
    canSetEnabled: Capability


class ExtensionList(BaseModel):
    items: list[ExtensionView]


class ExtensionConfig(BaseModel):
    """扩展的已保存配置及逐字段的编辑权限。"""

    fields: list[PluginField]
    hasSecret: list[str]
    capabilities: dict[str, Capability]


class ExtensionId(Input):
    id: str


class ExtensionConfigUpdate(Input):
    values: dict[str, PluginValue]
    secrets: dict[str, KeepSecret | ReplaceSecret | ClearSecret] = {}


class ExtensionEnabledUpdate(Input):
    enabled: bool


def _writable_plugin_config_class(meta: PluginMetadata | None) -> type[BaseSettings] | None:
    """只为已声明独立环境变量前缀的配置提供写入。"""
    config = meta.config if meta else None
    if config is not None and issubclass(config, BaseSettings) and config.model_config.get("env_prefix"):
        return config
    return None


def _installed_extension_views(ctx: Context) -> dict[str, ExtensionView]:
    from muika.plugin.enablement import disabled_plugins
    from muika.plugin.loader import discover_plugins, get_plugins
    from muika.plugin.manager import is_builtin_plugin

    installed = discover_plugins(ctx.require_core().config.plugins_dir)
    disabled = disabled_plugins()
    rows = {
        name: ExtensionView(
            id=name,
            name=name.rsplit(".", 1)[-1],
            description="",
            usage="",
            homepage="",
            builtin=False,
            enabled=name not in disabled,
            loaded=False,
            canConfigure=Capability(available=False, reason="unsupported"),
            canSetEnabled=Capability(available=True),
        )
        for name in sorted(installed)
        if not is_builtin_plugin(name)
    }
    for name, plugin in get_plugins().items():
        meta = plugin.meta
        builtin = is_builtin_plugin(name)
        configure = _writable_plugin_config_class(meta) is not None
        can_toggle = name in installed and not builtin
        rows[name] = ExtensionView(
            id=name,
            name=meta.name if meta else plugin.name,
            description=meta.description if meta else "",
            usage=meta.usage if meta else "",
            homepage=(meta.homepage or "") if meta else "",
            builtin=builtin,
            enabled=builtin or name not in disabled,
            loaded=True,
            canConfigure=Capability(available=configure, reason=None if configure else "unsupported"),
            canSetEnabled=Capability(
                available=can_toggle,
                reason="builtin_protected" if builtin else None if can_toggle else "unsupported",
            ),
        )
    return rows


def _require_extension(id: str, ctx: Context) -> ExtensionView:
    item = _installed_extension_views(ctx).get(id)
    if item is None:
        raise ApiError(404, "扩展未安装")
    return item


def _plugin_settings_model(id: str, ctx: Context) -> type[BaseSettings]:
    from muika.plugin.loader import get_plugins

    ctx.require_core()
    plugin = get_plugins().get(id)
    if plugin is None and id not in _installed_extension_views(ctx):
        raise ApiError(404, "扩展未安装")
    config = _writable_plugin_config_class(plugin.meta if plugin else None)
    if config is None:
        raise ApiError(403, "此扩展没有可保存的环境配置")
    return config


@dataclass(frozen=True)
class _Field:
    env: str
    kind: FieldKind
    options: tuple[str, ...] = ()


def _plugin_config_fields(model: type[BaseSettings]) -> dict[str, _Field]:
    prefix = str(model.model_config.get("env_prefix", "")).upper()
    fields: dict[str, _Field] = {}
    for name, info in model.model_fields.items():
        alias = info.validation_alias
        if alias is not None and (not isinstance(alias, str) or not alias.upper().startswith(prefix)):
            continue
        env = (alias or prefix + name).upper()
        annotation = info.annotation
        types = get_args(annotation) if get_origin(annotation) in (Union, UnionType) else (annotation,)
        choices = tuple(
            value for part in types if get_origin(part) is Literal for value in get_args(part) if isinstance(value, str)
        )
        if SecretStr in types or SecretBytes in types or info.repr is False:
            fields[name] = _Field(env, "password")
        elif choices:
            fields[name] = _Field(env, "select", choices)
        elif str in types:
            metadata = info.json_schema_extra
            secret = isinstance(metadata, dict) and metadata.get("writeOnly") is True
            fields[name] = _Field(env, "password" if secret else "text")
        elif bool in types:
            fields[name] = _Field(env, "check")
        elif int in types or float in types:
            fields[name] = _Field(env, "number")
    return fields


def _plugin_config_values(fields: dict[str, _Field], source: str) -> dict[str, str]:
    names = source_values(source, (field.env for field in fields.values()))
    return {name: names[field.env] for name, field in fields.items() if field.env in names}


def _secret_is_set(value: object) -> bool:
    if isinstance(value, (SecretStr, SecretBytes)):
        return bool(value.get_secret_value())
    return bool(value)


@declare_operation(routes, "extensions.list", "GET", "/extensions", Empty, Empty, ExtensionList)
async def extensions_list(ctx: Context, _params: Empty, _body: Empty) -> Result[ExtensionList]:
    items = _installed_extension_views(ctx)
    return Result(ExtensionList(items=list(items.values())))


@declare_operation(routes, "extensions.config", "GET", "/extensions/{id}/config", ExtensionId, Empty, ExtensionConfig)
async def extensions_config(ctx: Context, params: ExtensionId, _body: Empty) -> Result[ExtensionConfig]:
    """从插件原有配置声明生成表单，密钥只投影是否已设置。"""
    model = _plugin_settings_model(params.id, ctx)
    source = env_text()
    fields = _plugin_config_fields(model)
    try:
        saved = model.model_validate(_plugin_config_values(fields, source), by_name=True)
    except ValidationError as exc:
        raise ApiError(422, "扩展配置无效，请检查部署设置") from exc

    prompts, secrets, capabilities = [], [], {}
    managed = external_keys()
    for key, field in fields.items():
        value = getattr(saved, key)
        if field.kind == "password":
            if _secret_is_set(value):
                secrets.append(key)
            value = ""
        prompts.append(
            PluginField(
                key=key, kind=field.kind, value=value if value is not None else "", options=list(field.options) or None
            )
        )
        if field.env in managed:
            capabilities[key] = Capability(available=False, reason="env_managed")
    return Result(ExtensionConfig(fields=prompts, hasSecret=secrets, capabilities=capabilities))


@declare_operation(
    routes,
    "extensions.update_config",
    "PUT",
    "/extensions/{id}/config",
    ExtensionId,
    ExtensionConfigUpdate,
    ExtensionView,
)
async def extensions_update_config(
    ctx: Context, params: ExtensionId, body: ExtensionConfigUpdate
) -> Result[ExtensionView]:
    """使用插件原有配置类校验修改，在 Core 重启时生效。"""
    model = _plugin_settings_model(params.id, ctx)
    fields = _plugin_config_fields(model)
    secret_names = {key for key, field in fields.items() if field.kind == "password"}
    if not body.values.keys() <= (fields.keys() - secret_names) or not body.secrets.keys() <= secret_names:
        raise ApiError(422, "含未声明的字段，或密钥提交方式有误")
    edited = body.values.copy()
    for name, secret in body.secrets.items():
        if secret.action == "replace":
            edited[name] = secret.value
        elif secret.action == "clear":
            edited[name] = ""

    try:
        if edited:
            updated = edit_env(env_text(), {fields[key].env: value for key, value in edited.items()})
            model.model_validate(_plugin_config_values(fields, updated), by_name=True)
            atomic_write_text(env_path(), updated)
    except (ValidationError, ValueError) as exc:
        raise ApiError(422, "插件配置校验失败") from exc
    return Result(_require_extension(params.id, ctx))


@declare_operation(
    routes,
    "extensions.set_enabled",
    "PUT",
    "/extensions/{id}/enabled",
    ExtensionId,
    ExtensionEnabledUpdate,
    ExtensionView,
)
async def extensions_set_enabled(
    ctx: Context, params: ExtensionId, body: ExtensionEnabledUpdate
) -> Result[ExtensionView]:
    from muika.plugin.exceptions import PluginLoadError
    from muika.plugin.manager import get_plugin_manager

    item = _require_extension(params.id, ctx)
    if not item.canSetEnabled.available:
        raise ApiError(403, "此扩展不可修改启用状态")
    try:
        get_plugin_manager().set_enabled(params.id, body.enabled, origin="webui")
    except PermissionError as exc:
        raise ApiError(403, "此扩展不可修改启用状态") from exc
    except PluginLoadError as exc:
        raise ApiError(409, f"扩展启停失败（{exc.phase}）") from exc
    return Result(_require_extension(params.id, ctx))
