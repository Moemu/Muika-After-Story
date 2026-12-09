"""单文件插件安全部署测试。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from muika.config import mas_config
from muika.core.actions.tools._plugin import plugin_load
from muika.core.self_mod import SelfModError
from muika.core.self_mod.plugin_deployer import PluginDeployer
from muika.llm.context import ContextCompactor
from muika.plugin.exceptions import PluginImportError
from muika.plugin.loader import get_plugins, load_plugin, unload_plugin
from muika.plugin.manager import PluginManager
from muika.plugin.watcher import PluginFileHandler

pytestmark = pytest.mark.usefixtures("approved_review")


def _sha256(path: Path) -> str:
    """正式插件文件的当前哈希，供 ``deploy_if_unchanged`` 作为预览基线。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def plugins_command():
    plugin = load_plugin("muika.builtin_plugins.commands")
    yield plugin.module.plugins
    unload_plugin(plugin.package_name)


async def test_review_rejection_happens_before_plugin_probe(deploy_env, monkeypatch):
    from muika.core.code_review import CodeReviewer, ReviewDecision

    deployer, plugins, _ = deploy_env
    probe = AsyncMock(return_value=(True, "ok"))
    monkeypatch.setattr(deployer, "run_probe", probe)
    monkeypatch.setattr(
        CodeReviewer,
        "assess",
        AsyncMock(
            return_value=ReviewDecision(
                decision="revise",
                effect="self_modify",
                reason="The plugin duplicates handlers.",
                suggestions=["Remove the duplicate registration."],
                impact="插件尚未执行。",
            )
        ),
    )
    with pytest.raises(SelfModError, match="duplicates handlers"):
        await deployer.deploy_new(str(plugins / "reviewed.py"), "value = 1\n", "test")
    probe.assert_not_awaited()
    assert not (plugins / "reviewed.py").exists()


class FakeSelfModManager:
    """为部署事务提供内存版本栈。"""

    def __init__(self) -> None:
        self.before: dict[Path, list[str | None]] = {}
        self.events: list[str] = []

    async def apply(self, raw_path: str, content: str, reason: str, source: str = "self") -> str:
        path = Path(raw_path).resolve()
        old = path.read_text(encoding="utf-8") if path.exists() else None
        self.before.setdefault(path, []).append(old)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return "applied"

    async def revert(self, raw_path: str, revision_id=None, *, expected_sha256=None) -> str:
        path = Path(raw_path).resolve()
        old = self.before[path].pop()
        if old is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(old, encoding="utf-8")
        return "reverted"

    async def read_revert_target(self, raw_path: str, revision_id=None) -> str | None:
        path = Path(raw_path).resolve()
        return self.before[path][-1]

    async def record_event(self, raw_path: str, action: str, reason: str, source: str) -> int:
        self.events.append(action)
        return 1


@pytest.fixture
def deploy_env(tmp_path, monkeypatch):
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    monkeypatch.setattr(mas_config, "plugins_dir", str(plugins))
    monkeypatch.setattr(mas_config, "action_permission", "self_modify")
    fake = FakeSelfModManager()
    monkeypatch.setattr("muika.core.self_mod.plugin_deployer.get_self_mod_manager", lambda: fake)
    for name in list(sys.modules):
        if name == "plugins" or name.startswith("plugins."):
            sys.modules.pop(name, None)
    yield PluginDeployer(), plugins, fake
    for name in list(get_plugins()):
        if name.startswith("plugins."):
            unload_plugin(name)
    for name in list(sys.modules):
        if name == "plugins" or name.startswith("plugins."):
            sys.modules.pop(name, None)


def test_single_file_path_and_module_name_validation(deploy_env):
    deployer, plugins, _ = deploy_env
    path, module = deployer.resolve_plugin_path(str(plugins / "notes_2.py"))
    assert path == plugins / "notes_2.py"
    assert module == "plugins.notes_2"
    with pytest.raises(SelfModError):
        deployer.resolve_plugin_path(str(plugins / "Bad.py"))


def test_packages_and_management_paths_are_rejected(deploy_env):
    deployer, plugins, _ = deploy_env
    (plugins / "notes").mkdir()
    with pytest.raises(SelfModError):
        deployer.resolve_plugin_path(str(plugins / "notes.py"))
    with pytest.raises(SelfModError):
        deployer.resolve_plugin_path(str(plugins / "_staging" / "notes.py"))


def test_builtin_path_is_rejected(deploy_env):
    deployer, _, _ = deploy_env
    with pytest.raises(SelfModError):
        deployer.resolve_plugin_path("muika/builtin_plugins/plugins.py")


@pytest.mark.asyncio
async def test_subprocess_probe_succeeds(deploy_env):
    deployer, plugins, _ = deploy_env
    staging = plugins / "_staging"
    staging.mkdir()
    (staging / "ok.py").write_text("value = 1\n", encoding="utf-8")
    success, message = await deployer.run_probe("plugins._staging.ok")
    assert success, message


@pytest.mark.asyncio
async def test_subprocess_probe_reports_import_failure(deploy_env):
    deployer, plugins, _ = deploy_env
    staging = plugins / "_staging"
    staging.mkdir()
    (staging / "broken.py").write_text("raise RuntimeError('broken')\n", encoding="utf-8")
    success, message = await deployer.run_probe("plugins._staging.broken")
    assert not success
    assert "broken" in message


@pytest.mark.asyncio
async def test_subprocess_probe_times_out(deploy_env, monkeypatch):
    deployer, plugins, _ = deploy_env
    staging = plugins / "_staging"
    staging.mkdir()
    (staging / "slow.py").write_text("while True:\n    pass\n", encoding="utf-8")
    monkeypatch.setattr("muika.core.self_mod.plugin_deployer._PROBE_TIMEOUT", 0.1)
    success, message = await deployer.run_probe("plugins._staging.slow")
    assert not success
    assert "timed out" in message


@pytest.mark.asyncio
async def test_legal_new_plugin_requires_manual_activation(deploy_env):
    deployer, plugins, _ = deploy_env
    report = await deployer.deploy_new(str(plugins / "basic.py"), "value = 1\n", "test")
    assert "validated and staged" in report
    assert not (plugins / "basic.py").exists()
    assert "plugins.basic" not in get_plugins()
    report = await deployer.activate("basic")
    assert "Plugin activated" in report
    assert "plugins.basic" in get_plugins()


@pytest.mark.asyncio
async def test_static_failure_keeps_formal_file(deploy_env):
    deployer, plugins, _ = deploy_env
    target = plugins / "safe.py"
    target.write_text("value = 1\n", encoding="utf-8")
    with pytest.raises(SelfModError):
        await deployer.deploy_if_unchanged(str(target), "import subprocess\n", "unsafe", _sha256(target))
    assert target.read_text(encoding="utf-8") == "value = 1\n"


@pytest.mark.asyncio
async def test_probe_failure_creates_quarantine(deploy_env):
    deployer, plugins, _ = deploy_env
    target = plugins / "broken.py"
    with pytest.raises(SelfModError):
        await deployer.deploy_new(str(target), "raise RuntimeError('no')\n", "broken")
    assert not target.exists()
    assert list((plugins / "_quarantine").glob("q-*.json"))


@pytest.mark.asyncio
async def test_activation_failure_restores_old_file(deploy_env, monkeypatch, fake_llm_factory):
    deployer, plugins, _ = deploy_env
    target = plugins / "restore.py"
    old_code = (
        "from muika.plugin.func_call import on_function_call\n"
        "@on_function_call('restored tool')\ndef restored_probe():\n    return 'ok'\n"
    )
    target.write_text(old_code, encoding="utf-8")
    from muika.plugin.loader import load_plugin as real_load

    calls = 0

    def fail_once(name: str):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise PluginImportError(name, RuntimeError("main process conflict"))
        return real_load(name)

    monkeypatch.setattr("muika.core.self_mod.plugin_deployer.load_plugin", fail_once)
    await deployer.deploy_if_unchanged(str(target), "value = 2\n", "update", _sha256(target))
    with pytest.raises(SelfModError, match="Recovery succeeded"):
        await deployer.activate("restore")
    assert target.read_text(encoding="utf-8") == old_code
    from unittest.mock import MagicMock

    from muika.core.agent.agent import Agent
    from muika.core.state import MuikaState
    from muika.llm import ModelCompletions

    fake_model = fake_llm_factory(
        response=ModelCompletions(text='<agent_result status="completed">done</agent_result>')
    )
    agent = Agent.__new__(Agent)
    agent.action_lock = asyncio.Lock()
    agent.model = fake_model
    agent.compactor = ContextCompactor(fake_model)
    monkeypatch.setattr("muika.core.agent.agent.get_model_config", lambda name: fake_model.config)
    agent._skill_manager = MagicMock()
    agent._skill_manager.render_prompt_section.return_value = ""
    monkeypatch.setattr("muika.core.agent.agent.generate_prompt_from_template", lambda *args: "system")
    request = agent.build_request("test", MuikaState())
    assert "restored_probe" in {t.name for t in request.tools}


@pytest.mark.asyncio
async def test_new_activation_failure_deletes_formal_file(deploy_env, monkeypatch):
    deployer, plugins, _ = deploy_env
    target = plugins / "newfail.py"

    def fail(name: str):
        raise PluginImportError(name, RuntimeError("main process conflict"))

    monkeypatch.setattr("muika.core.self_mod.plugin_deployer.load_plugin", fail)
    await deployer.deploy_new(str(target), "value = 2\n", "new")
    with pytest.raises(SelfModError, match="Recovery succeeded"):
        await deployer.activate("newfail")
    assert not target.exists()


@pytest.mark.asyncio
async def test_deployer_revert_restores_old_plugin_or_deletes_new(deploy_env, monkeypatch):
    deployer, plugins, _ = deploy_env
    # 回滚也是她自己的修改：基线必须同步推进，重启后不得被报告为外部变更
    notified: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        "muika.core.self_mod.plugin_deployer.notify_plugin_change",
        lambda package_name, origin, action: notified.append((package_name, origin, action)),
    )
    old_target = plugins / "old.py"
    old_target.write_text("value = 1\n", encoding="utf-8")
    await deployer.deploy_if_unchanged(str(old_target), "value = 2\n", "update", _sha256(old_target))
    await deployer.activate("old")
    await deployer.revert(str(old_target))
    assert old_target.read_text(encoding="utf-8") == "value = 1\n"
    assert ("plugins.old", "self", "reload") in notified

    new_target = plugins / "created.py"
    await deployer.deploy_new(str(new_target), "value = 1\n", "create")
    await deployer.activate("created")
    await deployer.revert(str(new_target))
    assert not new_target.exists()
    assert "plugins.created" not in get_plugins()
    assert ("plugins.created", "self", "unload") in notified


def test_watcher_ignores_management_and_suppressed_events(deploy_env):
    _, plugins, _ = deploy_env
    manager = PluginManager()
    handler = PluginFileHandler(manager, plugins, Path.cwd())
    manager.suppress_watcher("plugins.notes", seconds=30)
    notes = plugins / "notes.py"
    notes.write_text("value = 1\n", encoding="utf-8")
    called = []
    manager.reload = lambda name: called.append(name) or True  # type: ignore[method-assign]
    handler._on_any_event(SimpleNamespace(src_path=str(notes), event_type="modified"))
    staging = plugins / "_staging"
    staging.mkdir()
    handler._on_any_event(SimpleNamespace(src_path=str(staging / "x.py"), event_type="modified"))
    assert called == []


@pytest.mark.asyncio
async def test_quarantine_hash_guard_and_restore(deploy_env, db_session, session_ctx_factory, monkeypatch):
    """哈希不符的隔离候选拒绝恢复；修正后重新验证并暂存，审计记录 stage/restore。"""
    from muika.core.self_mod import manager as manager_module
    from muika.core.self_mod.manager import SelfModManager
    from muika.database.crud import SelfModificationCRUD

    deployer, plugins, _ = deploy_env
    manager = SelfModManager()
    monkeypatch.setattr(manager_module, "get_session", lambda: session_ctx_factory(db_session))
    monkeypatch.setattr("muika.core.self_mod.plugin_deployer.get_self_mod_manager", lambda: manager)

    target = plugins / "recover.py"
    with pytest.raises(SelfModError):
        await deployer.deploy_new(str(target), "raise RuntimeError('bad')\n", "bad")
    metadata = next((plugins / "_quarantine").glob("q-*.json"))
    data = json.loads(metadata.read_text(encoding="utf-8"))
    candidate = metadata.with_suffix(".py")
    candidate.write_text("value = 3\n", encoding="utf-8")

    with pytest.raises(SelfModError, match="hash does not match"):
        await deployer.restore_quarantine(data["quarantine_id"])

    data["candidate_sha256"] = hashlib.sha256(candidate.read_bytes()).hexdigest()
    metadata.write_text(json.dumps(data), encoding="utf-8")
    report = await deployer.restore_quarantine(data["quarantine_id"])
    assert "validated and staged" in report
    actions = {record.action for record in await SelfModificationCRUD.list_recent(db_session, limit=10)}
    assert {"stage", "restore"} <= actions


@pytest.mark.asyncio
async def test_plugin_load_tool_activates_staged_candidate(deploy_env, monkeypatch):
    deployer, plugins, _ = deploy_env
    await deployer.deploy_new(str(plugins / "manual.py"), "value = 1\n", "manual")
    monkeypatch.setattr("muika.core.actions.tools._plugin.get_plugin_deployer", lambda: deployer)
    report = await plugin_load("manual")
    assert "Plugin activated" in report
    assert "plugins.manual" in get_plugins()


async def test_activation_rechecks_candidate_before_probe(deploy_env, monkeypatch):
    deployer, plugins, _ = deploy_env
    await deployer.deploy_new(str(plugins / "changed.py"), "value = 1\n", "manual")
    review = deployer._review

    async def change_during_review(target, content, reason):
        result = await review(target, content, reason)
        (plugins / "_staging/changed.py").write_text("raise RuntimeError('unreviewed')\n", encoding="utf-8")
        return result

    monkeypatch.setattr(deployer, "_review", change_during_review)
    probe = AsyncMock()
    monkeypatch.setattr(deployer, "run_probe", probe)
    with pytest.raises(SelfModError, match="changed during review"):
        await deployer.activate("changed")
    probe.assert_not_awaited()
    assert not (plugins / "changed.py").exists()


@pytest.mark.asyncio
async def test_quarantine_restore_response_hides_internal_tool_name(monkeypatch, plugins_command):
    """经真实命令派发：恢复成功的玩家可见文案是固定句子，deployer 内部报告被丢弃。"""
    from muika.plugin.command import CommandDispatcher

    deployer = SimpleNamespace(restore_quarantine=AsyncMock(return_value="Call plugin_load(name='x')"))
    monkeypatch.setattr(plugins_command, "get_plugin_deployer", lambda: deployer)
    replies: list[str] = []

    async def reply(content, resources, target) -> None:
        replies.append(content)

    monkeypatch.setattr(CommandDispatcher, "_instance", CommandDispatcher(MagicMock(), reply))

    await CommandDispatcher.get().dispatch("plugins quarantine restore q-20260829000000-12345678")

    deployer.restore_quarantine.assert_awaited_once_with("q-20260829000000-12345678")
    assert replies == ["[System] 该候选已通过重新验证，但尚未激活。Muika 可以在准备好后启用它。"]
    assert "plugin_load" not in replies[0]


def test_feature_switch_rejects_plugin_writes(deploy_env, monkeypatch):
    deployer, plugins, _ = deploy_env
    monkeypatch.setattr(mas_config, "action_permission", "write")
    with pytest.raises(SelfModError):
        deployer.resolve_plugin_path(str(plugins / "off.py"))


@pytest.mark.asyncio
async def test_drifted_source_is_rejected(deploy_env):
    import hashlib

    deployer, plugins, _ = deploy_env
    target = plugins / "preview.py"
    target.write_text("value = 1\n", encoding="utf-8")
    stale_hash = hashlib.sha256(b"value = 9\n").hexdigest()
    with pytest.raises(SelfModError):
        await deployer.deploy_if_unchanged(str(target), "value = 2\n", "stale base", stale_hash)
