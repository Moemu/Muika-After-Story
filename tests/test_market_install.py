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
    output = io.BytesIO()
    with ZipFile(output, "w") as archive:
        for path, body in files.items():
            archive.writestr(f"repo-commit/{path}", body)
    return output.getvalue()


def _entry(owner: str) -> dict[str, str]:
    return {
        "id": f"{owner}/foo",
        "kind": "plugin",
        "name": "Foo",
        "description": "Plugin test",
        "repository": f"{owner}/foo",
        "source": "branch",
        "branch": "main",
    }


def _plugin(name: str, *, fail_when_activated: bool = False) -> bytes:
    failure = (
        """if Path(__file__).parent.name == "plugins":
    raise SystemExit("formal load failed")
"""
        if fail_when_activated
        else ""
    )
    return _archive(
        {
            "foo.py": f"""
from pathlib import Path
from arclet.alconna import Alconna
from muika.plugin import PluginMetadata
from muika.plugin.command import on_alconna

metadata = PluginMetadata(name={name!r}, description="test", usage="")
command = on_alconna(Alconna({name!r}))
if Path(__file__).parent.name == "plugins":
    with (Path(__file__).parent.parent / "loads.txt").open("a") as log:
        log.write({name!r} + "\\n")
{failure}
""",
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("watch_plugins", [False, True])
async def test_market_restores_old_plugin_and_keeps_two_owners_separate(tmp_path, monkeypatch, watch_plugins):
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(mas_config, "data_dir", tmp_path / "data")
    monkeypatch.setattr(mas_config, "plugins_dir", "plugins")
    monkeypatch.delitem(sys.modules, "plugins", raising=False)
    manager = PluginManager()
    (tmp_path / "plugins").mkdir()
    candidates = {
        "alice/foo": ("a" * 40, _plugin("alice_first")),
        "bob/foo": ("b" * 40, _plugin("bob_first")),
    }

    async def index(*args, **kwargs):
        return json.dumps({"schema_version": 1, "entries": [_entry("alice"), _entry("bob")]}).encode()

    async def ref(session, entry, **kwargs):
        return entry.branch, candidates[entry.id][0]

    async def archive(session, repository, sha, **kwargs):
        assert sha == candidates[repository][0]
        return candidates[repository][1]

    monkeypatch.setattr(install, "download", index)
    monkeypatch.setattr(install, "resolve_source", ref)
    monkeypatch.setattr(install, "download_archive", archive)

    try:
        if watch_plugins:
            assert start_plugin_watcher(manager, tmp_path / "plugins") is not None
        await install.install("alice/foo", manager)
        await install.install("bob/foo", manager)
        await asyncio.sleep(0.2)
        assert (tmp_path / "plugins/alice__foo.py").exists()
        assert (tmp_path / "plugins/bob__foo.py").exists()
        assert (tmp_path / "loads.txt").read_text().splitlines() == ["alice_first", "bob_first"]

        candidates["alice/foo"] = ("c" * 40, _plugin("alice_broken", fail_when_activated=True))
        with pytest.raises(MarketError, match="Failed to load"):
            await install.install("alice/foo", manager, update=True)
        assert install.read_installations()["alice/foo"].sha == "a" * 40
        assert manager.list_loaded()["plugins.alice__foo"]["name"] == "alice_first"
        assert sum(command.plugin_package == "plugins.alice__foo" for command in get_commands()) == 1

        candidates["alice/foo"] = ("d" * 40, _plugin("alice_second"))
        await install.install("alice/foo", manager, update=True)
        assert manager.list_loaded()["plugins.alice__foo"]["name"] == "alice_second"
        await install.remove("alice/foo", manager)
        assert not (tmp_path / "plugins/alice__foo.py").exists()
        assert manager.list_loaded()["plugins.bob__foo"]["name"] == "bob_first"
    finally:
        if watch_plugins:
            stop_plugin_watcher()
        for owner in ("alice", "bob"):
            manager.unload(f"plugins.{owner}__foo")
        sys.modules.pop("plugins", None)


@pytest.mark.asyncio
async def test_project_dependency_takes_precedence_and_cannot_replace_mas(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["muika-after-story>=9999"]\n',
        encoding="utf-8",
    )
    (tmp_path / "requirements.txt").write_text("muika-after-story>=1\n", encoding="utf-8")
    with pytest.raises(MarketError, match=r"muika-after-story>=9999"):
        await install_dependencies(tmp_path, tmp_path)


def test_archive_rejects_escaped_paths(tmp_path):
    with pytest.raises(MarketError, match="Invalid archive path"):
        unpack_archive(_archive({"../outside.py": "bad"}), tmp_path / "extracted")
    assert not (tmp_path / "extracted/outside.py").exists()
    assert module_stem("alice/foo-bar") != module_stem("alice/foo_bar")
