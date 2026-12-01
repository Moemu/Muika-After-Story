"""将索引插件部署到现有插件目录，并管理本机安装记录。"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import os
import re
import shutil
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import aiohttp

from muika.config import mas_config
from muika.plugin.loader import get_plugins
from muika.plugin.manager import PluginManager
from muika.utils.logger import logger

from .catalog import (
    INDEX_SIZE,
    INDEX_URL,
    Entry,
    MarketError,
    download,
    download_archive,
    find_plugin_entry,
    legacy_module_stem,
    module_stem,
    parse_index,
    project_id,
    resolve_source,
    unpack_archive,
)
from .dependencies import install_dependencies, run_python

_LOCK = asyncio.Lock()
_GITHUB_TIMEOUT = aiohttp.ClientTimeout(total=60)
_INDEX_TIMEOUT = aiohttp.ClientTimeout(total=15)
_INDEX_CACHE = Path("plugin-market/plugins.json")
_INSTALLATIONS = Path("plugin-market/installed.json")


@dataclass(frozen=True)
class Installation:
    """本机管理的插件来源和安装位置。"""

    repository: str
    ref: str
    sha: str
    sha256: str
    filename: str
    entry: str | None = None


def _atomic_write(path: Path, payload: bytes) -> None:
    """先写临时文件，再替换目标。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(payload)
            output.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def read_installations() -> dict[str, Installation]:
    """读取本机记录，拒绝无效或越界的安装位置。"""
    path = mas_config.data_dir / _INSTALLATIONS
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        records = {key: Installation(**value) for key, value in raw.items()}
    except FileNotFoundError:
        return {}
    except (ValueError, TypeError, AttributeError, OSError) as exc:
        raise MarketError("The local installation records could not be read.") from exc

    for key, record in records.items():
        if not isinstance(record.filename, str) or record.filename.removesuffix(".py") not in {
            module_stem(key),
            legacy_module_stem(key),
        }:
            raise MarketError(f"Invalid installation path for {key}.")

    return records


def _write_installations(records: dict[str, Installation]) -> None:
    """保存插件安装记录。"""
    data = {key: asdict(record) for key, record in sorted(records.items())}
    payload = f"{json.dumps(data, indent=2)}\n".encode("utf-8")
    _atomic_write(mas_config.data_dir / _INSTALLATIONS, payload)


async def _refresh_index(session: aiohttp.ClientSession) -> dict[str, Entry]:
    """校验远端索引并更新本机缓存。"""
    payload = await download(session, INDEX_URL, INDEX_SIZE, proxy=mas_config.proxy)
    index = parse_index(payload)
    _atomic_write(mas_config.data_dir / _INDEX_CACHE, payload)
    return index


def cached_index() -> dict[str, Entry]:
    """读取最近一次成功获取的索引。"""
    try:
        return parse_index((mas_config.data_dir / _INDEX_CACHE).read_bytes())
    except (OSError, MarketError):
        return {}


async def read_index() -> tuple[dict[str, Entry], bool]:
    """刷新索引，离线时使用最近一次成功的缓存。"""
    try:
        async with aiohttp.ClientSession(timeout=_INDEX_TIMEOUT, trust_env=True) as session:
            return await _refresh_index(session), False
    except MarketError:
        if (mas_config.data_dir / _INDEX_CACHE).is_file():
            return cached_index(), True
        raise


def _plugins_root() -> tuple[Path, str]:
    """获取现有加载器可用的插件路径和包名。"""
    root = Path(mas_config.plugins_dir).resolve()
    try:
        parts = root.relative_to(Path.cwd().resolve()).parts
    except ValueError as exc:
        raise MarketError("The configured plugin directory must be inside the MAS instance.") from exc
    if not parts or any(not part.isidentifier() for part in parts):
        raise MarketError("The configured plugin directory must form a Python package path.")

    return root, ".".join(parts)


async def probe_candidate(module: str, candidate: Path, work: Path) -> None:
    """用与 Core 相同的解释器试加载暂存入口。"""
    runtime = work / "probe"
    runtime.mkdir()
    local_config = Path(".env")
    if local_config.is_file():
        shutil.copyfile(local_config, runtime / ".env")

    environment = os.environ.copy()
    old_path = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = os.pathsep.join(
        filter(None, (str(Path(__file__).resolve().parents[3]), str(Path.cwd()), old_path)),
    )
    environment["DATA_DIR"] = str(runtime / "data")
    environment["PLUGINS_DIR"] = str(candidate.parent)
    environment.pop("MUIKA_PLUGIN_ROOT", None)

    status, output = await run_python(
        "-m",
        "muika.plugin.market.check",
        module,
        str(candidate),
        cwd=runtime,
        env=environment,
        timeout=60,
    )
    if status or "MAS_MARKET_PROBE_OK" not in output.splitlines():
        # The probe uses local configuration. Only its final error line is shown in chat.
        logger.debug("Market plugin probe failed for {} (exit code {}):\n{}", module, status, output[-2000:])
        match = re.search(r"\n([\w.]+(?:Error|Exception)): ([^\n]*)", output)
        detail = f"{match[1]}: {match[2][:300]}" if match else f"exit {status}"
        raise MarketError(f"Plugin probe failed ({detail}). Check local settings.")


def _move_and_activate(
    manager: PluginManager,
    module: str,
    target: Path,
    candidate: Path,
    records: dict[str, Installation],
    item_id: str,
    installation: Installation,
) -> None:
    """替换文件并启用插件，失败时恢复原安装。"""
    existing = records.get(item_id)
    old_path = target.with_name(existing.filename) if existing else target
    recovery_dir = Path(tempfile.mkdtemp(prefix=".mas-plugin-backup-", dir=target.parent.parent))
    backup = recovery_dir / old_path.name
    was_loaded = module in manager.list_loaded()
    manager.suppress_watcher(module)

    moved = False
    unloaded = False
    try:
        if was_loaded:
            unloaded = manager.unload(module, origin="command")
            if not unloaded:
                raise MarketError("Failed to unload the previous plugin.")

        if old_path.exists():
            old_path.rename(backup)
        candidate.rename(target)
        moved = True
        importlib.invalidate_caches()
        if not manager.reload(module, origin="command"):
            raise MarketError("Failed to load the installed plugin.")

        _write_installations({**records, item_id: installation})
    except (Exception, SystemExit) as exc:
        try:
            if moved:
                if module in manager.list_loaded():
                    manager.unload(module, origin="command")
                target.rename(candidate)
            if backup.exists():
                backup.rename(old_path)
        except OSError as recovery:
            raise MarketError(f"Rollback failed. Previous plugin files may be in {recovery_dir}.") from recovery
        importlib.invalidate_caches()
        if unloaded and not manager.reload(module, origin="command"):
            raise MarketError("Restored the previous files, but could not reload the previous plugin.") from exc
        raise MarketError(str(exc)) from exc
    finally:
        manager.suppress_watcher(module)
        if not backup.exists():
            recovery_dir.rmdir()
    if backup.exists():
        shutil.rmtree(recovery_dir, ignore_errors=True)


def _check_install_path(root: Path, stem: str, previous: Installation | None) -> None:
    """拒绝覆盖未由索引管理的插件。"""
    for filename in (stem, f"{stem}.py"):
        path = root / filename
        managed = previous is not None and previous.filename == filename
        if path.is_symlink() or (path.exists() and not managed):
            raise MarketError(f"Install path is already occupied: {path}")


def _check_manual_conflict(root: Path, namespace: str, repository: str, previous: Installation | None) -> None:
    """检查磁盘上的手动安装，以及仍注册在内存中的旧模块。"""
    repo_name = repository.split("/", 1)[1]
    manual_names = {repo_name, repo_name.replace("-", "_")}
    manual_names |= {f"{name}.py" for name in manual_names}

    if root.is_dir():
        for child in root.iterdir():
            if child.name.lower() not in manual_names:
                continue
            if previous is not None and previous.filename == child.name:
                continue
            raise MarketError(
                f"A manually installed plugin already occupies {child.name!r}. "
                "Remove it before installing this entry from the index."
            )

    prefix = f"{namespace}."
    managed = previous.filename.removesuffix(".py") if previous else None
    for module in get_plugins():
        if not module.startswith(prefix):
            continue
        top_level = module.removeprefix(prefix).partition(".")[0]
        if top_level.lower() in manual_names and top_level != managed:
            raise MarketError(f"A manually installed plugin is still loaded: {module}.\n.plugins unload {module}")


async def install(item_id: str, manager: PluginManager, *, update: bool = False) -> str:
    """安装、修复或更新已有插件。"""
    key = project_id(item_id)
    async with _LOCK:
        records = read_installations()
        previous = records.get(key)
        if update and previous is None:
            raise MarketError(f"Plugin is not installed: {key}")

        root, namespace = _plugins_root()
        stem = previous.filename.removesuffix(".py") if previous else module_stem(key)
        module = f"{namespace}.{stem}"
        _check_install_path(root, stem, previous)

        async with aiohttp.ClientSession(timeout=_GITHUB_TIMEOUT, trust_env=True) as session:
            index = await _refresh_index(session)
            entry = index.get(key)
            if entry is None:
                raise MarketError(f"Plugin not found in the official index: {key}")
            if entry.kind != "plugin":
                raise MarketError(f"{key} is a persona template. Follow the repository instructions instead.")
            if entry.withdrawn:
                raise MarketError(f"Plugin has been withdrawn: {entry.withdrawn}")
            _check_manual_conflict(root, namespace, entry.repository, previous)

            if previous and not update:
                if entry.repository != previous.repository:
                    raise MarketError("The reviewed source changed. Use .plugin update to follow the new source.")
                ref, sha = previous.ref, previous.sha
                entry = replace(entry, entry=previous.entry)
            else:
                ref, sha = await resolve_source(session, entry, proxy=mas_config.proxy)
                if (
                    previous
                    and previous.sha == sha
                    and previous.repository == entry.repository
                    and previous.entry == entry.entry
                    and (root / previous.filename).exists()
                ):
                    return f"{key} 已是当前版本（{sha[:7]}）。如需修复依赖，运行 .plugin install {key}。"

            archive = await download_archive(session, entry.repository, sha, proxy=mas_config.proxy)

        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".mas-plugin-", dir=root.parent) as temp:
            work = Path(temp)
            source = unpack_archive(archive, work / "source")
            path = find_plugin_entry(source, entry)
            await install_dependencies(source, work)

            staging = work / "candidate"
            staging.mkdir()
            candidate = staging / (f"{stem}.py" if path.is_file() else stem)
            path.rename(candidate)
            await probe_candidate(module, candidate, work)
            _check_install_path(root, stem, previous)
            _check_manual_conflict(root, namespace, entry.repository, previous)

            record = Installation(
                entry.repository,
                ref,
                sha,
                hashlib.sha256(archive).hexdigest(),
                candidate.name,
                entry.entry,
            )
            _move_and_activate(manager, module, root / candidate.name, candidate, records, key, record)

        return f"{key} 已加载（{ref} · {sha[:7]}）。"


async def remove(item_id: str, manager: PluginManager) -> str:
    """离线卸载并移除索引管理的插件文件。"""
    key = project_id(item_id)
    async with _LOCK:
        records = read_installations()
        installation = records.pop(key, None)
        if installation is None:
            raise MarketError(f"Plugin is not installed: {key}")

        root, namespace = _plugins_root()
        target = root / installation.filename
        module = f"{namespace}.{installation.filename.removesuffix('.py')}"
        root.mkdir(parents=True, exist_ok=True)
        manager.suppress_watcher(module)
        was_loaded = module in manager.list_loaded()
        if was_loaded and not manager.unload(module, origin="command"):
            raise MarketError(f"Could not unload {key}.")

        with tempfile.TemporaryDirectory(prefix=".mas-plugin-", dir=root.parent) as temp:
            backup = Path(temp) / installation.filename
            try:
                if target.exists() or target.is_symlink():
                    target.rename(backup)
                _write_installations(records)
            except (OSError, MarketError) as exc:
                if backup.exists() or backup.is_symlink():
                    backup.rename(target)
                if was_loaded:
                    manager.reload(module, origin="command")
                raise MarketError(f"Could not remove {key}: {exc}") from exc
            finally:
                manager.suppress_watcher(module)

        return f"{key} 已移除。配置和数据已保留。"


def list_installed(manager: PluginManager) -> list[str]:
    """根据现有加载器和本机记录显示状态。"""
    records = read_installations()
    if not records:
        return []
    root, namespace = _plugins_root()
    loaded = manager.list_loaded()
    entries = cached_index()

    def render(key: str, record: Installation) -> str:
        """显示一项安装记录及其文件、加载和下架状态。"""
        module = f"{namespace}.{record.filename.removesuffix('.py')}"
        state = "已加载" if module in loaded else "未加载"
        if not (root / record.filename).exists():
            state = "插件文件缺失"

        entry = entries.get(key)
        withdrawal = f"，已下架：{entry.withdrawn}" if entry and entry.withdrawn else ""
        return f"- {key} · {record.ref} · {record.sha[:7]} · {state}{withdrawal}"

    return [render(key, record) for key, record in sorted(records.items())]
