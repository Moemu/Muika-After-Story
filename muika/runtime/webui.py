"""由长驻宿主启动 WebUI，并用标准输入的生命周期约束子进程。"""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

from muika.utils.logger import logger


class WebuiEnv(BaseModel):
    """宿主进程传给 WebUI 的内部环境变量。"""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    backend: str = Field("prod", alias="MUIKA_WEBUI_BACKEND")
    enabled: str = Field("1", alias="MUIKA_WEBUI_ENABLED")
    ipc_port: int | None = Field(None, alias="MUIKA_WEBUI_IPC_PORT")
    ipc_token: str | None = Field(None, alias="MUIKA_WEBUI_IPC_TOKEN")
    ready_file: Path | None = Field(None, alias="MUIKA_WEBUI_READY_FILE")
    peer_token: str | None = Field(None, alias="MUIKA_WEBUI_PEER_TOKEN")
    boot_nonce: str | None = Field(None, alias="MUIKA_BOOT_NONCE")

    @field_validator("ipc_port", mode="before")
    @classmethod
    def _blank_port(cls, value: object) -> object:
        return None if value in ("", None) else value

    @classmethod
    def from_mapping(cls, env: Mapping[str, str]) -> "WebuiEnv":
        """从进程环境或 .env 合并结果中读取。"""
        return cls.model_validate(dict(env))

    @property
    def enabled_flag(self) -> bool:
        """面板是否启用。"""
        return self.enabled.lower() not in {"0", "false", "off"}


def webui_prod_enabled(env: Mapping[str, str]) -> bool:
    """检查宿主是否需要启动生产面板站点。"""
    config = WebuiEnv.from_mapping(env)
    return config.enabled_flag and config.backend == "prod"


def start_webui(source_root: Path, env: dict[str, str]) -> subprocess.Popen[bytes] | None:
    if not WebuiEnv.from_mapping(env).enabled_flag:
        return None
    root = Path(env.get("MUIKA_WEBUI_ROOT", str(source_root / "webui"))).resolve()
    node = shutil.which(env.get("MUIKA_WEBUI_NODE", "node"), path=env.get("PATH"))
    if not node or not (root / "dist/index.html").is_file() or not (root / "server.ts").is_file():
        logger.info("[WebUI] Node or built WebUI assets are unavailable.")
        return None
    child_env = {
        "MUIKA_WEBUI_BACKEND": "prod",
        **env,
        "MUIKA_WEBUI_MANAGED": "1",
    }
    child_env.pop("IPC_SECRET", None)
    child_env.pop("MUIKA_WEBUI_PEER_TOKEN", None)
    try:
        return subprocess.Popen(
            [node, "server.ts"],
            cwd=root,
            env=child_env,
            stdin=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
        )
    except OSError as error:
        logger.warning(f"[WebUI] Could not start the panel: {error}")
        return None


def stop_webui(process: subprocess.Popen[bytes] | None) -> None:
    if process is None:
        return
    if process.stdin:
        process.stdin.close()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
