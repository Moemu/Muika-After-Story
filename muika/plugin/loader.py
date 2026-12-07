"""
实现插件的加载和管理

Attributes:
    _plugins (Dict[str, Plugin]): 插件注册表，存储已加载的插件
    _declared_plugins (Set[str]): 已声明插件注册表（不一定加载成功）
    _loading_plugin (ContextVar): 当前正在加载的插件包名，供 ``on_alconna`` /
        ``on_function_call`` 在注册时标记所有权

Functions:
    load_plugin: 加载单个插件
    load_plugins: 加载指定目录下的所有插件
    unload_plugin: 卸载单个插件并清理其注册的 commands / func_calls
    reload_plugin: 卸载后重新加载
    get_plugins: 获取已加载的插件列表
"""

import importlib
import inspect
import sys
from contextvars import ContextVar
from pathlib import Path
from typing import Dict, Optional, Set

from muika.config import mas_config
from muika.plugin.enablement import disabled_plugins
from muika.utils.logger import logger

from .exceptions import (
    PluginConflictError,
    PluginImportError,
    PluginLoadError,
    PluginLoadHookError,
    PluginRegistrationError,
    PluginReloadError,
)
from .lifecycle import clear_hooks, run_load_hooks, run_unload_hooks
from .models import Plugin, PluginMetadata
from .utils import path_to_module_name

_plugins: Dict[str, Plugin] = {}
"""插件注册表"""
_declared_plugins: Set[str] = set()
"""已声明插件注册表（不一定加载成功）"""
_loading_plugin: ContextVar[Optional[str]] = ContextVar("_loading_plugin", default=None)
"""当前正在加载的插件包名；供 on_alconna / on_function_call 读取以标记所有权。"""


def _disabled(module_name: str) -> bool:
    return not module_name.startswith("muika.builtin_plugins") and module_name in disabled_plugins()


def load_plugin(module_name: str) -> Plugin:
    """
    加载单个插件模块。

    加载期间通过 :data:`_loading_plugin` ContextVar 广播当前包名，
    模块内触发的 ``on_alconna`` / ``on_function_call`` 注册会读到该值，
    从而建立"命令/工具 → 插件"的归属关系，便于后续按插件卸载。

    :param module_name: 模块的全限定包名（如 ``"plugins.notes"``）
    :return: 插件对象
    :raises PluginLoadError: import、登记或 load 钩子失败
    """
    if _disabled(module_name):
        raise PluginLoadError(module_name, RuntimeError("The plugin is disabled."))
    return _load_plugin(module_name)


def _load_plugin(module_name: str) -> Plugin:
    if module_name in _declared_plugins:
        error = PluginConflictError(module_name)
        logger.warning(str(error))
        raise error

    _declared_plugins.add(module_name)
    phase = "import"
    try:
        logger.debug(f"加载 MAS 插件: {module_name}")
        token = _loading_plugin.set(module_name)
        try:
            module = importlib.import_module(module_name)
        finally:
            _loading_plugin.reset(token)

        phase = "registration"
        metadata: Optional[PluginMetadata] = getattr(module, "metadata", None)

        plugin = Plugin(
            name=metadata.name if metadata else module_name.rsplit(".", 1)[-1],
            module=module,
            package_name=module_name,
            meta=metadata,
        )

        _plugins[plugin.package_name] = plugin
        phase = "load hook"
        run_load_hooks(module_name)
        logger.success(f"Plugin loaded: {module_name}")

        return plugin

    except Exception as e:
        logger.error(f"加载插件 '{module_name}' 失败: {e}")
        _declared_plugins.discard(module_name)
        _plugins.pop(module_name, None)
        _purge_side_effects(module_name)
        error_type = {
            "import": PluginImportError,
            "registration": PluginRegistrationError,
            "load hook": PluginLoadHookError,
        }[phase]
        raise error_type(module_name, e) from e


def _purge_side_effects(package_name: str) -> None:
    """清理指定插件包注册的全部 commands / func_calls 及 sys.modules 条目。"""
    from .command import remove_commands_for_plugin
    from .func_call.caller import remove_callers_for_plugin

    removed_cmds = remove_commands_for_plugin(package_name)
    removed_calls = remove_callers_for_plugin(package_name)
    logger.debug(f"[PluginLoader] purge {package_name!r}: removed {removed_cmds} commands, {removed_calls} func_calls")

    for mod_name in [m for m in sys.modules if m == package_name or m.startswith(f"{package_name}.")]:
        del sys.modules[mod_name]
    clear_hooks(package_name)


def unload_plugin(package_name: str) -> bool:
    """卸载单个插件：从注册表移除并清理其注册的 commands / func_calls / sys.modules。

    :param package_name: 插件的 package_name（即模块全限定名）
    :return: 是否成功卸载（插件不存在返回 False）
    """
    if package_name not in _plugins:
        logger.warning(f"[PluginLoader] unload: plugin {package_name!r} not loaded")
        return False

    run_unload_hooks(package_name)
    _purge_side_effects(package_name)
    del _plugins[package_name]
    _declared_plugins.discard(package_name)

    logger.success(f"Plugin unloaded: {package_name}")
    return True


def reload_plugin(package_name: str) -> Plugin:
    """卸载后重新加载指定插件；若插件从未加载过则直接加载。

    :param package_name: 插件的 package_name
    :return: 重新加载后的 Plugin 对象
    :raises PluginLoadError: 卸载或加载失败
    """
    if package_name in _plugins and not unload_plugin(package_name):
        raise PluginReloadError(package_name)
    return load_plugin(package_name)


def discover_plugins(directory: Path | str, base_path: Path = Path.cwd()) -> dict[str, Path]:
    """按加载器规则查找插件入口。扫描只读取目录和文件名。"""
    entries: dict[str, Path] = {}
    root = Path(directory)
    if not root.is_dir():
        return entries
    for path in root.iterdir():
        if path.is_file() and path.suffix == ".py" and path.name != "__init__.py":
            module = path.with_suffix("")
        elif path.is_dir() and (path / "__init__.py").is_file():
            module = path
        elif path.is_dir() and (nested := path / path.name.lower().replace("-", "_")).exists():
            module = nested
        else:
            continue
        entries[path_to_module_name(module, base_path)] = path
    return entries


def load_plugins(*plugins_dirs: Path | str, base_path: Path = Path.cwd()) -> set[Plugin]:
    """加载目录中已启用的插件，隔离单个插件的加载失败。"""
    plugins = set()
    for directory in plugins_dirs:
        for module_name in discover_plugins(directory, base_path):
            if _disabled(module_name):
                logger.info("[PluginLoader] Skipped disabled plugin {} from {}", module_name, directory)
                continue
            try:
                plugins.add(_load_plugin(module_name))
            except PluginLoadError as exc:
                logger.error(str(exc))
    return plugins


def _get_caller_plugin_name() -> Optional[str]:
    """
    获取当前调用插件名
    （默认跳过 `MAS` 本身及其内嵌插件）
    """
    current_frame = inspect.currentframe()
    if current_frame is None:
        return None

    # find plugin
    frame = current_frame
    while frame := frame.f_back:  # type: ignore
        module_name = (module := inspect.getmodule(frame)) and module.__name__

        if module_name is None:
            return None

        # skip muika it self
        package_name = module_name.split(".", maxsplit=1)[0]
        if package_name == "muika" and not module_name.startswith("muika.builtin_plugins"):
            continue

        # 将模块路径拆解为层级列表（例如 a.b.c → ["a", "a.b", "a.b.c"]）
        module_segments = module_name.split(".")
        candidate_paths = [".".join(module_segments[: i + 1]) for i in range(len(module_segments))]

        # 从长到短查找最长匹配
        for candidate in reversed(candidate_paths):
            if candidate in _declared_plugins:
                return candidate.split(".")[-1]

    return None


def get_plugins() -> Dict[str, Plugin]:
    """
    获取插件列表
    """
    return _plugins


def get_plugin_by_module_name(module_name: str) -> Optional[Plugin]:
    """
    通过包名获取插件对象
    """
    while True:
        if module_name in _plugins:
            return _plugins[module_name]
        if "." not in module_name:
            return None
        module_name = module_name.rsplit(".", 1)[0]


def get_plugin_data_dir() -> Path:
    """
    获取 Muika-After-Story 插件数据目录

    对于 MAS 的插件，它们的插件目录位于 MAS 的插件目录中下的 `plugins` 文件夹，并以插件名命名
    """
    plugin_name = _get_caller_plugin_name()
    plugin_name = plugin_name or ".unknown"

    plugin_dir = mas_config.data_dir / "plugin"
    plugin_dir = plugin_dir.joinpath(plugin_name).resolve()
    plugin_dir.mkdir(parents=True, exist_ok=True)

    logger.debug(plugin_dir)

    return plugin_dir
