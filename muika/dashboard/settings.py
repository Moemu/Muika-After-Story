"""实例设置的实际值、待生效值和写操作。"""

from __future__ import annotations

import io
import json
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfoNotFoundError

from dotenv import dotenv_values
from dotenv.parser import parse_stream
from pydantic import BaseModel, JsonValue

from muika.config import atomic_write_text

from .contract import (
    ApiError,
    Context,
    Empty,
    Input,
    Operations,
    Result,
    declare_operation,
)

routes = Operations()
_ALIASES = {
    "agent_model": ("AGENT_MODEL", "BUTLER_MODEL"),
    "heartbeat_intensity": ("HEART_INTENSITY", "HEARTBEAT_INTENSITY"),
}


def env_path() -> Path:
    return Path(os.environ.get("MUIKA_SETTINGS_FILE", ".env"))


def external_keys() -> set[str]:
    keys = os.environ.get("MUIKA_EXTERNAL_ENV_KEYS")
    return set(json.loads(keys)) if keys is not None else {key.upper() for key in os.environ}


def _env_keys(name: str) -> tuple[str, ...]:
    return _ALIASES.get(name, (name.upper(),))


def env_text() -> str:
    path = env_path()
    return path.read_text(encoding="utf-8-sig") if path.is_file() else ""


def source_values(source: str, names: Iterable[str]) -> dict[str, str]:
    values = {key.upper(): value for key, value in dotenv_values(stream=io.StringIO(source)).items()}
    managed = external_keys()
    values.update({key.upper(): value for key, value in os.environ.items() if key.upper() in managed})
    result = {}
    for name in names:
        aliases = _env_keys(name)
        for key in sorted(aliases, key=lambda key: key not in managed):
            if (value := values.get(key)) is not None:
                result[name] = value
                break
    return result


def edit_env(source: str, updates: dict[str, JsonValue]) -> str:
    keys = {key for name in updates for key in _env_keys(name)}
    if keys & external_keys():
        raise ApiError(403, "此字段由部署环境管理")
    text = "".join(
        line.original.string
        for line in parse_stream(io.StringIO(source))
        if not line.key or line.key.upper() not in keys
    )
    if text and not text.endswith("\n"):
        text += "\n"
    for name, value in updates.items():
        raw = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if any(mark in raw for mark in ("\r", "\n", "$" + "{")):
            raise ValueError("Expected a single literal dotenv value.")
        quoted = raw.replace("\\", "\\\\").replace("'", "\\'")
        text += f"{_env_keys(name)[0]}='{quoted}'\n"
    return text


def managed(name: str) -> bool:
    return bool(external_keys().intersection(_env_keys(name)))


class SettingsValues(Input):
    """设置 API 公开的字段。保存时由 MASConfig 校验。"""

    player_timezone: str = ""
    enable_agent: bool = True
    agent_model: str = ""
    session_summarize_model: str = ""
    heartbeat_intensity: Literal["low", "medium", "high", "off"] = "off"
    enable_auto_reflection: bool = True
    action_permission: Literal["read_only", "write", "self_modify"] = "write"
    code_review_mode: Literal["auto", "manual"] = "auto"
    code_review_model: str = ""
    fs_allowed_paths: list[str] = []
    plugin_import_blacklist: list[str] = ["subprocess", "socket", "ctypes", "multiprocessing", "shutil"]
    load_user_skills: bool = False
    enable_plugin_hot_reload: bool = False
    proxy: str = ""
    log_level: str = "INFO"
    mas_log_only: bool = False
    data_dir: str = "data"
    plugins_dir: str = "plugins"
    scratch_retention_days: int = 3
    self_mod_backup_dir: str = "./data/self_modifications"
    self_change_awareness_enabled: bool = True
    self_change_settle_seconds: float = 60
    self_change_min_interval_seconds: float = 300
    self_change_max_defer_seconds: float = 86400


class SettingsView(BaseModel):
    effective: SettingsValues
    pending: dict[str, JsonValue]


class SettingsUpdate(SettingsView):
    changes: dict[str, Literal["applied", "restart_required"]]


def _public(values: dict[str, JsonValue]) -> SettingsValues:
    fields = {name: values[name] for name in SettingsValues.model_fields}
    for key, value in fields.items():
        if value is None:
            fields[key] = ""
    proxy = urlsplit(str(fields["proxy"]))
    fields["proxy"] = proxy._replace(netloc=proxy.netloc.rsplit("@", 1)[-1], query="", fragment="").geturl()
    for name in ("data_dir", "plugins_dir", "self_mod_backup_dir"):
        if fields[name]:
            fields[name] = str(Path(str(fields[name])).resolve())
    return SettingsValues.model_validate(fields)


def _read(ctx: Context, source: str) -> SettingsView:
    config = ctx.require_core().config
    effective = _public(config.model_dump(mode="json"))
    config_type = type(config)
    values = source_values(source, config_type.model_fields.keys() - {"ipc_secret"})
    try:
        desired = config_type.model_validate(
            {
                **{
                    key: json.loads(value) if isinstance(config_type.model_fields[key].default, list) else value
                    for key, value in values.items()
                },
                "ipc_secret": config.ipc_secret,
            },
            by_name=True,
        )
        after = _public(desired.model_dump(mode="json")).model_dump(mode="json")
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ApiError(422, "本地配置文件包含无效设置") from exc
    before = effective.model_dump(mode="json")
    return SettingsView(
        effective=effective, pending={key: value for key, value in after.items() if value != before[key]}
    )


@declare_operation(routes, "settings.get", "GET", "/settings", Empty, Empty, SettingsView)
async def settings_get(ctx: Context, _params: Empty, _body: Empty) -> Result[SettingsView]:
    return Result(_read(ctx, env_text()))


@declare_operation(routes, "settings.patch", "PATCH", "/settings", Empty, SettingsValues, SettingsUpdate)
async def settings_patch(ctx: Context, _params: Empty, body: SettingsValues) -> Result[SettingsUpdate]:
    """保存设置，返回生效值与待重启值。"""
    values = body.model_dump(mode="json", exclude_unset=True)
    source = env_text()
    try:
        updated = edit_env(source, values) if values else source
        view = _read(ctx, updated)
        names = ctx.require_core().model_manager.configs
        effective = view.effective.model_dump()
        for key in ("agent_model", "session_summarize_model", "code_review_model"):
            if (name := view.pending.get(key, effective[key])) and name not in names:
                raise ValueError("Unknown referenced model.")
        if "data_dir" in values and not Path(values["data_dir"]).is_dir():
            raise ValueError("Data directory must exist before switching.")
    except ValueError as exc:
        raise ApiError(422, "无法保存设置，请核对来源、时区和模型引用") from exc
    if values:
        atomic_write_text(env_path(), updated)
    changes: dict[str, Literal["applied", "restart_required"]] = {
        key: "restart_required" if key in view.pending else "applied" for key in values
    }
    return Result(SettingsUpdate(effective=view.effective, pending=view.pending, changes=changes))
