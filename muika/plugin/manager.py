"""插件生命周期协调器：管理加载、卸载和重载。

模块级单例通过 :func:`get_plugin_manager` 访问。builtin_plugins 不允许通过该
协调器卸载（会破坏核心命令）——仅用户 plugins/ 下的插件可热重载。
"""

from __future__ import annotations

import threading
import time
from typing import Callable, Optional

from muika.config import mas_config
from muika.plugin.command import _commands
from muika.plugin.enablement import disabled_plugins, set_disabled
from muika.plugin.exceptions import PluginLoadError
from muika.plugin.func_call.caller import _caller_data
from muika.plugin.lifecycle import run_unload_hooks
from muika.plugin.loader import (
    _plugins,
    discover_plugins,
    get_plugins,
    load_plugin,
    reload_plugin,
    unload_plugin,
)
from muika.utils.logger import logger

_BUILTIN_PREFIX = "muika.builtin_plugins"
"""builtin 插件的 module 前缀；拒绝通过本管理器卸载。"""


def is_builtin_plugin(package_name: str) -> bool:
    """判断插件是否为 builtin 内置插件。"""
    return package_name.startswith(_BUILTIN_PREFIX)


PluginChangeObserver = Callable[[str, str, str], None]
"""插件变更观察者回调 ``(package_name, origin, action)``。

由 Core 启动时经 :func:`set_plugin_change_observer` 注册，避免插件层反向
依赖核心层；未注册时插件变更不产生任何感知记录。
"""

_change_observer: Optional[PluginChangeObserver] = None


def set_plugin_change_observer(observer: Optional[PluginChangeObserver]) -> None:
    """注册（或解除）插件变更观察者。"""
    global _change_observer
    _change_observer = observer


class PluginManager:
    """管理插件生命周期和文件监听抑制。"""

    def __init__(self) -> None:
        self._watcher_suppression: dict[str, float] = {}
        self._watcher_lock = threading.Lock()

    def set_enabled(self, package_name: str, enabled: bool, *, origin: str = "command") -> None:
        """切换本地插件。失败时保留原来的启用状态，并抛出加载错误。"""
        if is_builtin_plugin(package_name):
            raise PermissionError("Built-in plugins are always enabled.")
        if package_name not in discover_plugins(mas_config.plugins_dir):
            raise PluginLoadError(package_name, FileNotFoundError("Plugin entry not found."))
        if enabled:
            self._enable(package_name, origin)
        else:
            self._disable(package_name, origin)

    def _enable(self, package_name: str, origin: str) -> None:
        if package_name in get_plugins():
            return
        was_disabled = package_name in disabled_plugins()
        set_disabled(package_name, False)
        try:
            load_plugin(package_name)
        except PluginLoadError:
            if was_disabled:
                set_disabled(package_name, True)
            raise
        if _change_observer is not None:
            _change_observer(package_name, origin, "load")

    def _disable(self, package_name: str, origin: str) -> None:
        set_disabled(package_name, True)
        if package_name not in get_plugins():
            return
        try:
            if not self.unload(package_name, origin=origin):
                raise PluginLoadError(package_name, RuntimeError("The plugin could not be unloaded."))
        except Exception:
            if package_name in get_plugins():
                set_disabled(package_name, False)
            raise

    def unload(self, package_name: str, origin: str = "command") -> bool:
        """卸载指定插件。

        builtin 插件拒绝卸载（返回 False）。
        :param origin: 变更来源（``runtime`` / ``command``），用于感知归因。
        """
        if package_name.startswith(_BUILTIN_PREFIX):
            logger.warning(f"[PluginManager] refusing to unload builtin plugin {package_name!r}")
            return False
        if unload_plugin(package_name):
            if _change_observer is not None:
                _change_observer(package_name, origin, "unload")
            return True
        return False

    def reload(self, package_name: str, origin: str = "command") -> bool:
        """重载指定插件。

        :param origin: 变更来源（``runtime`` / ``command``），用于感知归因。
        """
        if package_name.startswith(_BUILTIN_PREFIX):
            logger.warning(f"[PluginManager] refusing to reload builtin plugin {package_name!r}")
            return False
        try:
            reload_plugin(package_name)
        except PluginLoadError as exc:
            logger.error(str(exc))
            return False
        if _change_observer is not None:
            _change_observer(package_name, origin, "reload")
        return True

    def reload_all_user_plugins(self) -> list[str]:
        """重载所有用户插件（非 builtin）。返回成功重载的 package_name 列表。"""
        reloaded: list[str] = []
        for package_name in list(get_plugins().keys()):
            if package_name.startswith(_BUILTIN_PREFIX):
                continue
            if self.reload(package_name):
                reloaded.append(package_name)
        return reloaded

    def suppress_watcher(self, package_name: str, seconds: float = 3.0) -> None:
        """临时忽略指定插件的文件监听事件。"""
        with self._watcher_lock:
            self._watcher_suppression[package_name] = time.monotonic() + seconds

    def is_watcher_suppressed(self, package_name: str) -> bool:
        """检查指定插件的文件监听事件是否仍被忽略。"""
        with self._watcher_lock:
            deadline = self._watcher_suppression.get(package_name)
            if deadline is None:
                return False
            if deadline <= time.monotonic():
                self._watcher_suppression.pop(package_name, None)
                return False
            return True

    def shutdown_all(self) -> None:
        """对所有已加载插件执行 unload 钩子。"""
        for package_name in list(get_plugins()):
            run_unload_hooks(package_name)

    @staticmethod
    def list_loaded() -> dict[str, dict]:
        """列出已加载插件的概要信息。

        返回 ``{package_name: {"name": ..., "commands": N, "func_calls": M, "is_builtin": bool}}``。
        """
        result: dict[str, dict] = {}
        for package_name, plugin in _plugins.items():
            cmd_count = sum(1 for c in _commands if c.plugin_package == package_name)
            call_count = sum(1 for c in _caller_data.values() if c.plugin_package == package_name)
            result[package_name] = {
                "name": plugin.name,
                "commands": cmd_count,
                "func_calls": call_count,
                "is_builtin": is_builtin_plugin(package_name),
            }
        return result


_plugin_manager: Optional[PluginManager] = None


def get_plugin_manager() -> PluginManager:
    """获取单例 PluginManager。"""
    global _plugin_manager
    if _plugin_manager is None:
        _plugin_manager = PluginManager()
    return _plugin_manager
