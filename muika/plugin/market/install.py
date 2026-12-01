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
    module_stem,
    parse_index,
    project_id,
    resolve_source,
    unpack_archive,
)
from .dependencies import install_dependencies, run_python

_LOCK = asyncio.Lock()


@dataclass(frozen=True)
class Installation:
    """本机管理的插件来源和安装位置。"""

    repository: str
    ref: str
    sha: str
    sha256: str
    filename: str
    entry: str | None = None


def _data_path(name: str) -> Path:
    return mas_config.data_dir / "plugin-market" / name


def _atomic_write(path: Path, payload: bytes) -> None:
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
    path = _data_path("installed.json")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        result = {}
        for key, value in raw.items():
            installation = Installation(**value)
            stem = module_stem(key)
            if installation.filename not in {stem, f"{stem}.py"}:
                raise MarketError(f"Invalid installation path for {key}.")
            result[key] = installation
        return result
    except FileNotFoundError:
        return {}
    except (ValueError, TypeError, AttributeError, OSError) as exc:
        raise MarketError("The local installation records could not be read.") from exc


def _write_installations(records: dict[str, Installation]) -> None:
    _atomic_write(
        _data_path("installed.json"),
        json.dumps(
            {key: asdict(value) for key, value in sorted(records.items())},
            indent=2,
        ).encode("utf-8")
        + b"\n",
    )


def _github_session() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60), trust_env=True)


async def _refresh_index(session: aiohttp.ClientSession) -> dict[str, Entry]:
    payload = await download(session, INDEX_URL, INDEX_SIZE, proxy=mas_config.proxy)
    index = parse_index(payload)
    _atomic_write(_data_path("index-v1.json"), payload)
    return index


def cached_index() -> dict[str, Entry]:
    """读取最近一次成功获取的索引。"""
    try:
        return parse_index(_data_path("index-v1.json").read_bytes())
    except (OSError, MarketError):
        return {}


async def read_index() -> tuple[dict[str, Entry], bool]:
    """刷新索引，离线时使用最近一次成功的缓存。"""
    try:
        async with _github_session() as session:
            return await _refresh_index(session), False
    except MarketError:
        if _data_path("index-v1.json").is_file():
            return cached_index(), True
        raise


def _plugins_root() -> tuple[Path, str]:
    root = Path(mas_config.plugins_dir).resolve()
    try:
        parts = root.relative_to(Path.cwd().resolve()).parts
    except ValueError as exc:
        raise MarketError("The configured plugin directory must be inside the MAS instance.") from exc
    if not parts or any(not part.isidentifier() for part in parts):
        raise MarketError("The configured plugin directory must form a Python package path.")
    return root, ".".join(parts)


def _stage_plugin(path: Path, entry: Entry, work: Path) -> Path:
    name = module_stem(entry.id)
    staging = work / "candidate"
    staging.mkdir()
    target = staging / (f"{name}.py" if path.is_file() else name)
    path.rename(target)
    return target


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
        # The probe uses local configuration. Full diagnostic output is kept out of the chat reply.
        logger.debug("Market plugin probe failed for {} (exit code {}).", module, status)
        error_type = re.search(r"\n([\w.]+(?:Error|Exception)):", output)
        raise MarketError(
            f"Plugin probe failed ({error_type[1] if error_type else f'exit {status}'}). Check local settings."
        )


def _move_and_activate(
    manager: PluginManager,
    module: str,
    target: Path,
    candidate: Path,
    records: dict[str, Installation],
    item_id: str,
    installation: Installation,
) -> None:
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


async def install(item_id: str, manager: PluginManager, *, update: bool = False) -> str:
    """安装、修复或更新已有插件。"""
    key = project_id(item_id)
    async with _LOCK:
        records = read_installations()
        previous = records.get(key)
        if update and previous is None:
            raise MarketError(f"Plugin is not installed: {key}")
        root, namespace = _plugins_root()
        stem = module_stem(key)
        module = f"{namespace}.{stem}"
        for filename in (stem, f"{stem}.py"):
            path = root / filename
            if (path.exists() or path.is_symlink()) and (
                previous is None or previous.filename != filename or path.is_symlink()
            ):
                raise MarketError(f"Install path is already occupied: {path}")

        async with _github_session() as session:
            index = await _refresh_index(session)
            entry = index.get(key)
            if entry is None or entry.kind != "plugin":
                raise MarketError(f"Plugin not found in the official index: {key}")
            if entry.withdrawn:
                raise MarketError(f"Plugin has been withdrawn: {entry.withdrawn}")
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
                    return f"{key} 已是当前版本。运行 .plugin install {key} 可修复依赖。"
            archive = await download_archive(session, entry.repository, sha, proxy=mas_config.proxy)

        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".mas-plugin-", dir=root.parent) as temp:
            work = Path(temp)
            source = unpack_archive(archive, work / "source")
            path = find_plugin_entry(source, entry)
            await install_dependencies(source, work)
            candidate = _stage_plugin(path, entry, work)
            await probe_candidate(module, candidate, work)
            # A manual installation may have appeared while the download or probe was running.
            for filename in (stem, f"{stem}.py"):
                path = root / filename
                if (path.exists() or path.is_symlink()) and (
                    previous is None or previous.filename != filename or path.is_symlink()
                ):
                    raise MarketError(f"Install path is already occupied: {path}")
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
        module = f"{namespace}.{module_stem(key)}"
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
    lines = []
    for key, record in sorted(records.items()):
        module = f"{namespace}.{module_stem(key)}"
        state = "已加载" if module in loaded else "未加载"
        if not (root / record.filename).exists():
            state = "插件文件缺失"
        entry = entries.get(key)
        if entry and entry.withdrawn:
            state += f"，已下架：{entry.withdrawn}"
        lines.append(f"- {key} · {record.ref} · {record.sha[:7]} · {state}")
    return lines
