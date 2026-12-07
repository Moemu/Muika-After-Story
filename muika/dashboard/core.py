"""面板请求绑定的 Core、进程和运行配置。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import TYPE_CHECKING

import psutil
from sqlalchemy.ext.asyncio import AsyncSession

from muika.config import (
    MODELS_CONFIG_PATH,
    MASConfig,
    ModelConfigManager,
    get_model_config_manager,
    mas_config,
)
from muika.database.db import get_session

from .market import MarketOperations
from .settings import env_text, source_values

if TYPE_CHECKING:
    from muika.core.loop import Muika
    from muika.ipc.core_link import CoreLink


class CoreDashboard:
    """绑定已运行的 Core 和配置所有者。"""

    def __init__(self, core: Muika, link: Callable[[], CoreLink | None]) -> None:
        self.core = core
        self.link = link
        self.started = int(psutil.Process().create_time() * 1000)
        self.market = MarketOperations(self)

    @property
    def model_manager(self) -> ModelConfigManager:
        return get_model_config_manager()

    @property
    def config(self) -> MASConfig:
        return mas_config

    @property
    def models_path(self) -> Path:
        return MODELS_CONFIG_PATH

    def database_session(self) -> AbstractAsyncContextManager[AsyncSession]:
        """读取数据库，避免把轮询计入 Core 活动。"""
        return get_session(record_activity=False)

    def model_references(self, field: str) -> set[str]:
        """找出运行配置与待生效设置中的模型引用。"""
        current = mas_config.model_dump().get(field)
        pending = source_values(env_text(), (field,)).get(field)
        return {value for value in (current, pending) if isinstance(value, str) and value}

    def node_id(self) -> str:
        link = self.link()
        return link.store.origin if link else mas_config.core_node_name

    def target(self) -> str:
        link = self.link()
        return link.name if link else mas_config.core_node_name
