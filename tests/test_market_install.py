"""验证索引安装的命名、生命周期和宿主依赖保护。"""

import asyncio
import io
import json
import sys
from zipfile import ZipFile

import pytest

from muika.config import mas_config
from muika.plugin.command import get_commands
from muika.plugin.manager import PluginManager
from muika.plugin.market import install
from muika.plugin.market.catalog import MarketError, module_stem, unpack_archive
from muika.plugin.market.dependencies import install_dependencies
from muika.plugin.watcher import start_plugin_watcher, stop_plugin_watcher


def _archive(files: dict[str, str]) -> bytes:
    """将测试插件整理成与 GitHub 归档相同的目录布局。"""
    output = io.BytesIO()
    with ZipFile(output, "w") as archive:
        for path, body in files.items():
            archive.writestr(f"repo-commit/{path}", body)
    return output.getvalue()


def _entry(owner: str, repo: str = "foo") -> dict[str, str]:
    """构造原有索引格式的 MAS 插件条目。"""
    return {
        "kind": "plugin",
        "description": "Plugin test",
        "repo": f"https://github.com/{owner}/{repo}",
        "module": "",
        "source": "branch",
        "branch": "main",
    }


def _plugin(name: str, *, package: bool = False, fail_when_activated: bool = False) -> bytes:
    """创建可区分试加载与正式加载的测试插件。"""
    failure = (
        """if install_directory.name == "plugins":
    raise RuntimeError("formal load failed")
"""
        if fail_when_activated
        else ""
    )
    return _archive(
        {
            ("foo_bar/__init__.py" if package else "foo_bar.py"): f"""
from pathlib import Path
from arclet.alconna import Alconna
from muika.plugin import PluginMetadata
from muika.plugin.command import on_alconna

metadata = PluginMetadata(name={name!r}, description="test", usage="")
command = on_alconna(Alconna({name!r}))
install_directory = Path(__file__).parents[{1 if package else 0}]
if install_directory.name == "plugins":
    with (install_directory.parent / "loads.txt").open("a") as log:
        log.write({name!r} + "\\n")
{failure}
""",
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("watch_plugins", [False, True])
async def test_market_restores_old_plugin_and_keeps_two_owners_separate(tmp_path, monkeypatch, watch_plugins):
    """验证同名插件共存，正式加载失败后仍能使用旧版。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(mas_config, "data_dir", tmp_path / "data")
    monkeypatch.setattr(mas_config, "plugins_dir", "plugins")
    monkeypatch.delitem(sys.modules, "plugins", raising=False)
    manager = PluginManager()
    (tmp_path / "plugins").mkdir()
    alice, bob = "alice/foo-bar", "bob/foo-bar"
    alice_module, bob_module = "plugins.alice__foo-bar", "plugins.bob__foo-bar"
    candidates = {
        alice: ("a" * 40, _plugin("alice_first")),
        bob: ("b" * 40, _plugin("bob_first", package=True)),
    }

    async def index(*args, **kwargs):
        """同时提供传统条目和可安装的 MAS 条目。"""
        entries = {
            "picstatus": {
                "module": "muicebot_plugin_status",
                "description": "Legacy Muicebot plugin",
                "repo": "https://github.com/MuikaAI/Muicebot-Plugin-Status",
            },
            alice: _entry("alice", "foo-bar"),
            bob: _entry("bob", "foo-bar"),
        }
        return json.dumps(entries).encode()

    async def ref(session, entry, **kwargs):
        """返回测试插件目前发布的提交。"""
        return entry.branch, candidates[entry.id][0]

    async def archive(session, repository, sha, **kwargs):
        """返回被固定到指定提交的测试源码。"""
        assert sha == candidates[repository][0]
        return candidates[repository][1]

    monkeypatch.setattr(install, "download", index)
    monkeypatch.setattr(install, "resolve_source", ref)
    monkeypatch.setattr(install, "download_archive", archive)

    try:
        entries, cached = await install.read_index()
        assert not cached
        assert set(entries) == {alice, bob}

        if watch_plugins:
            assert start_plugin_watcher(manager, tmp_path / "plugins") is not None
        await install.install(alice, manager)
        await install.install(bob, manager)
        await asyncio.sleep(0.2)
        assert (tmp_path / "plugins/alice__foo-bar.py").exists()
        assert (tmp_path / "plugins/bob__foo-bar/__init__.py").is_file()
        assert (tmp_path / "loads.txt").read_text().splitlines() == ["alice_first", "bob_first"]

        candidates[alice] = ("c" * 40, _plugin("alice_broken", fail_when_activated=True))
        with pytest.raises(MarketError, match="Failed to load"):
            await install.install(alice, manager, update=True)
        assert install.read_installations()[alice].sha == "a" * 40
        assert manager.list_loaded()[alice_module]["name"] == "alice_first"
        assert sum(command.plugin_package == alice_module for command in get_commands()) == 1

        candidates[alice] = ("d" * 40, _plugin("alice_second"))
        await install.install(alice, manager, update=True)
        assert manager.list_loaded()[alice_module]["name"] == "alice_second"
        await install.remove(alice, manager)
        assert not (tmp_path / "plugins/alice__foo-bar.py").exists()
        assert manager.list_loaded()[bob_module]["name"] == "bob_first"
    finally:
        if watch_plugins:
            stop_plugin_watcher()
        for module in (alice_module, bob_module):
            if module in manager.list_loaded():
                manager.unload(module)
        sys.modules.pop("plugins", None)


@pytest.mark.asyncio
async def test_project_dependency_takes_precedence_and_cannot_replace_mas(tmp_path):
    """校验冲突的项目声明，并在调用 pip 之前停止。"""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["muika-after-story>=9999"]\n',
        encoding="utf-8",
    )
    (tmp_path / "requirements.txt").write_text("muika-after-story>=1\n", encoding="utf-8")
    with pytest.raises(MarketError, match=r"muika-after-story>=9999"):
        await install_dependencies(tmp_path, tmp_path)


def test_archive_rejects_escaped_paths(tmp_path):
    """拒绝能从归档根目录逃逸的路径。"""
    with pytest.raises(MarketError, match="Invalid archive path"):
        unpack_archive(_archive({"../outside.py": "bad"}), tmp_path / "extracted")
    assert not (tmp_path / "extracted/outside.py").exists()


def test_local_module_names_distinguish_repository_punctuation():
    """仓库的标点变化以及新旧命名不能指向同一个路径。"""
    assert module_stem("MuikaAI/MAS-Plugin-Status") == "muikaai__mas-plugin-status"
    assert module_stem("alice/foo-bar") != module_stem("alice/foo_bar")
    assert module_stem("alice/foo.bar") != module_stem("alice/foo_bar")
    assert module_stem("alice/foo_hbar") != "alice__foo_hbar"


@pytest.mark.asyncio
async def test_market_repairs_and_removes_legacy_installation(tmp_path, monkeypatch):
    """旧记录仍指向原模块，修复后仍可列出和移除。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(mas_config, "data_dir", tmp_path / "data")
    monkeypatch.setattr(mas_config, "plugins_dir", "plugins")
    monkeypatch.delitem(sys.modules, "plugins", raising=False)
    key = "alice/foo-bar"
    filename = "alice__foo_hbar.py"
    module = "plugins.alice__foo_hbar"
    target = tmp_path / "plugins" / filename
    target.parent.mkdir()
    target.write_text("", encoding="utf-8")
    record = tmp_path / "data/plugin-market/installed.json"
    record.parent.mkdir(parents=True)
    metadata = {"repository": key, "ref": "main", "sha": "a" * 40, "sha256": "b" * 64, "filename": filename}
    record.write_text(json.dumps({key: metadata}), encoding="utf-8")

    async def index(*args, **kwargs):
        """提供旧记录对应的现有索引条目。"""
        return json.dumps({key: _entry("alice", "foo-bar")}).encode()

    async def archive(session, repository, sha, **kwargs):
        """返回旧记录所指向的版本。"""
        assert (repository, sha) == (key, "a" * 40)
        return _plugin("legacy_repaired")

    monkeypatch.setattr(install, "download", index)
    monkeypatch.setattr(install, "download_archive", archive)
    manager = PluginManager()
    try:
        assert manager.reload(module)
        await install.install(key, manager)
        assert target.is_file()
        assert manager.list_loaded()[module]["name"] == "legacy_repaired"
        assert any(row.endswith("已加载") for row in install.list_installed(manager))

        await install.remove(key, manager)
        assert not target.exists()
        assert module not in manager.list_loaded()
        assert install.list_installed(manager) == []
    finally:
        if module in manager.list_loaded():
            manager.unload(module)
        sys.modules.pop("plugins", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("files_removed", [False, True], ids=["on-disk", "still-loaded"])
async def test_manual_plugin_blocks_market_install(tmp_path, monkeypatch, files_removed):
    """手动安装仍在磁盘或内存中时，索引安装应停止。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(mas_config, "data_dir", tmp_path / "data")
    monkeypatch.setattr(mas_config, "plugins_dir", "plugins")
    monkeypatch.delitem(sys.modules, "plugins", raising=False)
    repository = tmp_path / "plugins/Foo"
    package = repository / "foo"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")

    async def index(*args, **kwargs):
        """提供一条与手动插件同仓库的索引条目。"""
        return json.dumps({"alice/foo": _entry("alice")}).encode()

    async def unexpected_resolve(*args, **kwargs):
        """冲突应在解析插件来源前报告。"""
        pytest.fail("Resolved a source before rejecting the manual installation")

    monkeypatch.setattr(install, "download", index)
    monkeypatch.setattr(install, "resolve_source", unexpected_resolve)
    manager = PluginManager()
    module = "plugins.Foo.foo"
    try:
        if files_removed:
            assert manager.reload(module)
            repository.rename(tmp_path / "removed")
            message = r"still loaded: plugins\.Foo\.foo"
        else:
            message = "manually installed"

        with pytest.raises(MarketError, match=message):
            await install.install("alice/foo", manager)
    finally:
        if module in manager.list_loaded():
            manager.unload(module)
        sys.modules.pop("plugins.Foo", None)
        sys.modules.pop("plugins", None)


@pytest.mark.asyncio
async def test_manual_single_file_blocks_market_install(tmp_path, monkeypatch):
    """单文件手动安装同样会被识别为冲突。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(mas_config, "data_dir", tmp_path / "data")
    monkeypatch.setattr(mas_config, "plugins_dir", "plugins")
    (tmp_path / "plugins").mkdir()
    (tmp_path / "plugins/foo.py").write_text("", encoding="utf-8")

    async def index(*args, **kwargs):
        """提供一条与手动插件同仓库的索引条目。"""
        return json.dumps({"alice/foo": _entry("alice")}).encode()

    monkeypatch.setattr(install, "download", index)

    with pytest.raises(MarketError, match="manually installed"):
        await install.install("alice/foo", PluginManager())


@pytest.mark.asyncio
async def test_template_entry_is_not_installable(tmp_path, monkeypatch):
    """人格模板只展示，不通过插件安装命令部署。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(mas_config, "data_dir", tmp_path / "data")
    monkeypatch.setattr(mas_config, "plugins_dir", "plugins")

    async def index(*args, **kwargs):
        """提供一条人格模板条目。"""
        return json.dumps(
            {
                "alice/persona": {
                    "kind": "template",
                    "description": "Persona test",
                    "repo": "https://github.com/alice/persona",
                    "module": "persona.jinja2",
                    "source": "branch",
                    "branch": "main",
                }
            }
        ).encode()

    monkeypatch.setattr(install, "download", index)

    with pytest.raises(MarketError, match="persona template"):
        await install.install("alice/persona", PluginManager())
