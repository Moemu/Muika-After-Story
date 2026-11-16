"""``Muika._parse_reply_tags``（标签解析）与 ``get_think_mode``（认知管线选择）测试。

``get_think_mode`` 用 ``__new__`` 构造实例，绕开 ``__init__`` 触发的 LLM/DB 加载。
"""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from muika.core.events import TimeTickEvent, UserMessageEvent, UserMessagePayload
from muika.core.loop import Muika, ParsedReply
from muika.core.memory import MemoryManager, MemoryQuery
from muika.core.state import ActiveTopicState, MuikaState
from muika.llm import ModelCompletions, ModelConfig, ModelRequest
from muika.llm.context import ContextCompactor
from muika.models import Message

pytestmark = pytest.mark.usefixtures("daytime_initiative")


def test_restart_tag_is_private_and_never_taken_from_inner_monologue():
    tag = '<restart workspace_id="20260913_120000_abcdef12">'
    assert Muika._parse_reply_tags(f"<heart>{tag}</heart>继续聊吧。").restart_workspace_id is None
    parsed = Muika._parse_reply_tags(f"待会见。{tag}")
    assert parsed.clean_reply == "待会见。"
    assert parsed.restart_workspace_id == "20260913_120000_abcdef12"


@pytest.mark.parametrize("tag", ["<restart>", "<restart/>", "<restart />"])
def test_plain_restart_tag_is_distinct_from_no_restart(tag):
    parsed = Muika._parse_reply_tags(f"待会见。{tag}")
    assert parsed.restart_requested and parsed.restart_workspace_id is None
    assert parsed.clean_reply == "待会见。"
    assert not Muika._parse_reply_tags(f"<heart>{tag}</heart>继续聊吧。").restart_requested


@pytest.mark.parametrize(
    "tag", ['<restart workspace_id="invalid">', '<restart><restart workspace_id="20260913_120000_abcdef12">']
)
def test_invalid_or_conflicting_restart_tags_do_not_fall_back_to_plain_restart(tag):
    parsed = Muika._parse_reply_tags(f"待会见。{tag}")
    assert not parsed.restart_requested and parsed.clean_reply == "待会见。"


async def test_prepared_change_allows_chat_then_restarts_after_farewell(engine, monkeypatch):
    calls = []
    ws_id = "20260913_120000_abcdef12"

    async def restart(workspace_id, trigger, confirm_memory_loss=False):
        calls.append((workspace_id, trigger, confirm_memory_loss))
        assert engine.executor.send_message.await_args.args[0] == "好哦，待会见。"

    engine.restart.handler = restart
    engine.brain.generate_reply = AsyncMock(
        side_effect=[
            "做好了。需要重新醒来才会生效，你想现在重启，还是再聊一会？",
            "嗯，那就再陪我一会。",
            f'好哦，待会见。<restart workspace_id="{ws_id}">',
        ]
    )
    for message in ("按你说的做吧", "再聊一会"):
        await engine._run_brain_pipeline(UserMessageEvent(UserMessagePayload(Message(message=message))))
        assert calls == []
    await engine._run_brain_pipeline(
        UserMessageEvent(UserMessagePayload(Message(message="现在就重启吧"))),
    )
    assert calls == [(ws_id, "user_message: 好哦，待会见。", False)]
    engine.agent.model.ask.assert_not_called()


@pytest.mark.parametrize("ws_id", [None, "20260913_120000_abcdef12"])
async def test_background_initiative_can_restart_after_saving_its_reply(engine, monkeypatch, ws_id):
    calls = []

    async def restart(workspace_id, trigger, confirm_memory_loss=False):
        calls.append((workspace_id, trigger, confirm_memory_loss))
        assert engine.memory.recent_turns[-1].content == "准备好了。"

    engine.restart.handler = restart
    tag = f'<restart workspace_id="{ws_id}">' if ws_id else "<restart>"
    engine.brain.generate_reply = AsyncMock(return_value=f"准备好了。{tag}")
    await engine._run_brain_pipeline(TimeTickEvent())
    assert calls == [(ws_id, "time_tick: 准备好了。", False)]
    engine.agent.model.ask.assert_not_called()


async def test_plain_restart_needs_no_confirmation_or_proposal(engine, monkeypatch):
    from muika.config import mas_config

    monkeypatch.setattr(mas_config, "action_permission", "read_only")
    engine.restart.handler = AsyncMock()
    engine.brain.generate_reply = AsyncMock(return_value="待会见。<restart>")
    message = "刚才那个插件好像影响了你的状态。"
    await engine._run_brain_pipeline(UserMessageEvent(UserMessagePayload(Message(message=message))))
    engine.restart.handler.assert_awaited_once_with(None, "user_message: 待会见。", False)
    engine.agent.model.ask.assert_not_called()


async def test_autonomous_restart_reports_handler_failure(engine, monkeypatch):
    engine.restart.handler = AsyncMock(side_effect=ValueError("This Core was not started through a supervised entry."))
    engine.brain.generate_reply = AsyncMock(return_value='准备好了。<restart workspace_id="20260913_120000_abcdef12">')
    await engine._run_brain_pipeline(TimeTickEvent())
    engine.restart.handler.assert_awaited_once_with("20260913_120000_abcdef12", "time_tick: 准备好了。", False)
    event = engine.event_queue.get_nowait()
    assert event.task_id == "control-error" and "Restart did not start" in event.report


@pytest.mark.parametrize("action", ["complete", "cancel"])
async def test_restart_saves_task_control_before_handoff(engine, action):
    task = await engine.agent_tasks.submit("Prepare change", "Make the change")
    await engine.agent_tasks.handoff()
    engine._god_mode = True
    body = '<agent_result status="completed">Change verified.</agent_result>' if action == "complete" else "Stop it."
    engine.brain.generate_reply = AsyncMock(
        return_value=f'<agent task_id="{task.id}" action="{action}">{body}</agent>待会见。<restart>'
    )
    snapshots = []

    async def restart(workspace_id, trigger, confirm_memory_loss=False):
        saved = next(item for item in await engine.agent_tasks.store.load() if item.id == task.id)
        snapshots.append(saved)

    engine.restart.handler = restart
    await engine._run_brain_pipeline(TimeTickEvent())
    assert len(snapshots) == 1
    assert snapshots[0].status == ("completed" if action == "complete" else "cancelled")
    if action == "complete":
        assert snapshots[0].report.summary == "Change verified."
        assert not snapshots[0].handoff
    else:
        assert snapshots[0].cancel_requested


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("Hello there", {"clean_reply": "Hello there", "memory_contents": [], "agent_commands": [], "target": None}),
        ("<memory>She likes tea</memory>", {"memory_contents": ["She likes tea"], "clean_reply": ""}),
        ("<memory>one</memory> <memory>two</memory>", {"memory_contents": ["one", "two"]}),
        ("<memory>   </memory>", {"memory_contents": []}),
        ("<agent> run cmd </agent>", {"agent_commands": ["run cmd"], "clean_reply": ""}),
        ("<AGENT>xyz</AGENT>", {"agent_commands": ["xyz"]}),
        ("Hi <target: qq>", {"target": "qq", "clean_reply": "Hi"}),
        ("<target: a> <target: b>", {"target": "b"}),
        ("<timeout: 10min>", {"timeout": 600.0}),
        ("<timeout: 2h>", {"timeout": 7200.0}),
        ("<timeout: someday>", {"timeout": None, "clean_reply": ""}),
        ("<enable_god_mode>", {"god_mode": True}),
        ("<enable_god_mode/>", {"god_mode": True}),
        ("<do_nothing>", {"do_nothing": True, "clean_reply": ""}),
    ],
)
def test_parse_tags(reply, expected):
    parsed = Muika._parse_reply_tags(reply)
    for name, value in expected.items():
        assert getattr(parsed, name) == value, name


def test_parse_heart_stripped():
    r = Muika._parse_reply_tags("<heart>secret thoughts</heart>hello")
    assert r == ParsedReply(
        clean_reply="hello",
        memory_contents=[],
        agent_commands=[],
        target=None,
        heart_cot=["secret thoughts"],
    )


def test_parse_heart_before_memory_ordering():
    r = Muika._parse_reply_tags("<heart>h</heart><memory>m</memory><do_nothing>")
    assert r.memory_contents == ["m"]
    assert r.do_nothing is True
    assert r.heart_cot == ["h"]
    assert r.clean_reply == ""


def test_parse_combined():
    r = Muika._parse_reply_tags(
        "Hello <memory>m</memory> <agent>cmd</agent> <target: t> <timeout: 1h> <enable_god_mode>"
    )
    assert r == ParsedReply(
        clean_reply="Hello",
        memory_contents=["m"],
        agent_commands=["cmd"],
        intention_ids=[None],
        target="t",
        timeout=3600.0,
        god_mode=True,
    )


def _engine() -> Muika:
    m = Muika.__new__(Muika)
    m.state = MuikaState()
    m.memory = MemoryManager()
    m._timeout_task = None
    return m


def _user_event() -> UserMessageEvent:
    return UserMessageEvent(payload=UserMessagePayload(message=Message(message="hi")))


def _tick() -> TimeTickEvent:
    return TimeTickEvent()


@pytest.mark.parametrize(
    ("changes", "event", "expected"),
    [
        ({}, _user_event(), "emotional"),
        ({}, _tick(), None),
        ({"active_topic": ActiveTopicState(topic_id="t", topic_seed="s", topic_type="trivia")}, _tick(), None),
        ({"loneliness": 0.9}, _tick(), "emotional"),
        ({"loneliness": 0.9, "last_proactive_at": datetime.now() - timedelta(seconds=60)}, _tick(), None),
        ({"boredom": 0.61}, _tick(), "topic"),
        ({"curiosity": 0.7}, _tick(), "topic"),
        ({"loneliness": 0.9, "boredom": 0.9}, _tick(), "emotional"),
    ],
)
def test_think_mode(changes, event, expected):
    engine = _engine()
    # 主动发言新增"玩家安静"门槛：默认刚说过话的 state 不能触发主动管线。
    engine.state.last_interaction = datetime.now() - timedelta(minutes=30)
    for name, value in changes.items():
        setattr(engine.state, name, value)
    with patch("muika.core.loop.random", return_value=0.0):
        assert engine.get_think_mode(event) == expected
    if "curiosity" in changes:
        assert engine.state.curiosity == 0.0


def test_think_mode_greeting_window_fires(monkeypatch):
    engine = _engine()
    engine.state.last_interaction = datetime.now() - timedelta(hours=2)
    monkeypatch.setattr("muika.core.topics.greetings.GREETING_SLOTS", {"always": (0, 24)})
    monkeypatch.setattr(engine.memory, "hour_active_rate", lambda hour: True)
    assert engine.get_think_mode(_tick()) == "topic"


def test_think_mode_greeting_requires_quiet(monkeypatch):
    engine = _engine()
    engine.state.last_interaction = datetime.now() - timedelta(minutes=30)
    monkeypatch.setattr("muika.core.topics.greetings.GREETING_SLOTS", {"always": (0, 24)})
    monkeypatch.setattr(engine.memory, "hour_active_rate", lambda hour: True)
    assert engine.get_think_mode(_tick()) is None


def test_think_mode_greeting_requires_active_hour(monkeypatch):
    engine = _engine()
    engine.state.last_interaction = datetime.now() - timedelta(hours=2)
    monkeypatch.setattr("muika.core.topics.greetings.GREETING_SLOTS", {"always": (0, 24)})
    monkeypatch.setattr(engine.memory, "hour_active_rate", lambda hour: False)
    assert engine.get_think_mode(_tick()) is None


@pytest.mark.parametrize("opening", ["<heart>", "<HEART>"])
def test_incomplete_heart_hides_private_text_and_commands(opening):
    parsed = Muika._parse_reply_tags(f"Hello{opening}private<agent>run</agent><memory>secret</memory><enable_god_mode>")
    assert parsed.clean_reply == "Hello"
    assert parsed.agent_commands == []
    assert parsed.memory_contents == []
    assert not parsed.god_mode


@pytest.fixture
def engine(monkeypatch, redirect_get_session):
    for name in ("MuikaBrain", "Agent", "TopicManager", "DigestAgent", "ReflectionAgent"):
        monkeypatch.setattr(f"muika.core.loop.{name}", MagicMock())
    engine = Muika(MagicMock(send_message=AsyncMock()), asyncio.Queue())
    engine.topic_manager.record_topic_used = AsyncMock()
    engine.topic_manager.mark_engaged = AsyncMock()
    engine.topic_manager.kind_budget_block = AsyncMock(return_value=None)
    engine.reflection.maybe_reflect = AsyncMock()
    engine.agent.model.config = ModelConfig(provider="_echo")
    engine.agent.model.ask = AsyncMock(return_value=ModelCompletions(text="We talked about a small personal detail."))
    engine.brain.compactor = ContextCompactor(engine.agent.model)
    engine.agent.memory_reasoner.compactor = ContextCompactor(engine.agent.model)
    return engine


async def test_god_mode_enables_tools_and_isolates_resources(engine, tmp_path):
    from muika.models import Resource
    from muika.plugin.func_call.context import ToolContext, get_dependencies

    requests = []
    capture = tmp_path / "capture.png"
    capture.write_bytes(b"image fixture")
    resource = Resource(type="image", path=str(capture), mimetype="image/png")

    async def generate_reply(**kwargs):
        requests.append(kwargs["god_mode"])
        context = get_dependencies()[ToolContext]
        assert isinstance(context, ToolContext)
        assert context.state is engine.state
        assert context.executor is engine.executor
        assert context.resources == []
        if len(requests) == 1:
            return "<heart>I want to act.</heart><enable_god_mode>"
        if len(requests) == 2:
            context.resources.append(resource)
        return "Done."

    engine.brain.generate_reply = generate_reply
    await engine._run_brain_pipeline(TimeTickEvent())
    handoff = await asyncio.wait_for(engine.event_queue.get(), timeout=1)
    await engine._process_event(handoff, 0)
    await engine._run_brain_pipeline(_user_event())
    assert requests == [False, True, True]
    assert engine.executor.send_message.await_args_list[0].kwargs["resources"] == [resource]
    assert engine.executor.send_message.await_args_list[1].kwargs["resources"] == []
    assert get_dependencies()[ToolContext] is None


async def test_chat_and_session_end_keep_background_task(engine):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def step(request, messages, *, prepare_context=None):
        if prepare_context is not None:
            request, messages = await prepare_context(engine.agent.model, request, messages, force=False)
        entered.set()
        await release.wait()
        return ModelCompletions(text='<agent_result status="completed">Verified.</agent_result>')

    engine.agent.action_lock = asyncio.Lock()
    engine.agent.build_request = lambda command, state=None, *, read_only=False: ModelRequest(command, tools=[])
    engine.agent.model.step = step
    engine.brain.generate_reply = AsyncMock(side_effect=["我去看看。<agent>Develop Daily</agent>", "我在呢。"])
    worker = asyncio.create_task(engine.agent_tasks.run())
    try:
        await engine._run_brain_pipeline(UserMessageEvent(payload=UserMessagePayload(message=Message(message="开始"))))
        await asyncio.wait_for(entered.wait(), 1)
        task = next(iter(engine.agent_tasks.tasks.values()))
        await asyncio.wait_for(
            engine._run_brain_pipeline(
                UserMessageEvent(payload=UserMessagePayload(message=Message(message="陪我聊会儿")))
            ),
            1,
        )
        assert engine.executor.send_message.await_args.args[0] == "我在呢。"
        await engine._handle_session_end()
        assert engine.agent_tasks.tasks[task.id] is task
        assert task.status == "running"
        release.set()
        result = await asyncio.wait_for(engine.event_queue.get(), 1)
        assert result.task_id == task.id and result.status == "completed"
    finally:
        release.set()
        await engine.agent_tasks.close()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def test_session_end_keeps_raw_material_and_saves_dialogue_summary(engine):
    await engine.memory.add_context("user", "A small detail worth keeping.")
    session_id = engine.memory.session.session_id
    await engine._handle_session_end()
    assert engine.memory.session.session_id != session_id
    assert not engine.memory.recent_turns
    hits = await engine.memory.search(MemoryQuery(terms=["small detail"]))
    assert len(hits) == 1
    assert await engine.memory.recent_diaries(datetime.now().date()) == []
    engine.agent.model.ask.assert_awaited_once()
    assert engine.memory.snapshot.latest_dialogue_summary == "We talked about a small personal detail."


async def test_shutdown_waits_for_background_cleanup(engine):
    entered = asyncio.Event()
    cleaned = asyncio.Event()

    async def work():
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()

    task = engine.start_background_task(work())
    engine._arm_timeout(60)
    await entered.wait()
    await engine.stop()
    assert task.done()
    assert cleaned.is_set()
    assert not engine._tasks
    assert engine._timeout_task is None


async def test_failed_memory_does_not_discard_following_silent_notes(engine):
    engine.brain.generate_reply = AsyncMock(return_value="<do_nothing><memory>first</memory><memory>second</memory>")
    engine.memory.record_silence = AsyncMock()
    # 第一次是沉默轮原始输出的回写（辅助行为），之后才是 memory 内容；
    # 第 2 次（first）失败时，后续 second 不能被丢弃。
    engine.memory.add_material = AsyncMock(side_effect=[None, RuntimeError("offline"), None])
    await engine._run_brain_pipeline(TimeTickEvent())
    await asyncio.gather(*list(engine._tasks))
    contents = [call.args[1] for call in engine.memory.add_material.await_args_list]
    assert contents[1:3] == ["first", "second"]
    engine.executor.send_message.assert_not_awaited()


async def test_idle_session_end_does_not_depend_on_summary_service(engine):
    from muika.core.constants import SESSION_IDLE_TIMEOUT

    engine.agent.model.ask = AsyncMock(side_effect=RuntimeError("Summary service unavailable"))
    engine.state.last_interaction = datetime.now() - timedelta(seconds=SESSION_IDLE_TIMEOUT + 1)
    engine._last_digest_time = datetime.now().timestamp()
    await engine.memory.add_context("user", "I will return.", timestamp=engine.state.last_interaction)
    await engine._tick_idle(TimeTickEvent(), 0)
    event = engine.event_queue.get_nowait()
    assert event.type == "session_end"
    await engine._process_event(event, 0)
    await engine._tick_idle(TimeTickEvent(), 0)
    assert engine.event_queue.empty()
    assert "I will return." in await engine.memory.read_source("experience:1")


def test_private_state_updates_are_typed_and_never_visible():
    parsed = Muika._parse_reply_tags('I hear you.<state>{"mood":"hurt","reason":"A broken promise"}</state>')
    assert parsed.clean_reply == "I hear you."
    assert parsed.state_updates[0].mood == "hurt"
    invalid = Muika._parse_reply_tags('Hello<state>{"mood":123}</state>')
    assert invalid.clean_reply == "Hello" and invalid.state_updates == []
    incomplete = Muika._parse_reply_tags('Hello<state>{"mood":"secret"')
    assert incomplete.clean_reply == "Hello"


async def test_dissonance_initiative_allows_silence_and_uses_cooldown(engine):
    from muika.core.memory.models import Intention

    engine.memory.persistent.dissonance = 0.7
    engine.memory.persistent.intentions = [Intention(id="poem", description="Read a poem")]
    # 主动发言新增"玩家安静"门槛（10 分钟），此处用安静 30 分钟的玩家。
    engine.state.last_interaction = datetime.now() - timedelta(minutes=30)
    assert engine.get_think_mode(TimeTickEvent()) == "emotional"
    engine.brain.generate_reply = AsyncMock(return_value="<do_nothing>")
    await engine._run_brain_pipeline(TimeTickEvent())
    assert engine.get_think_mode(TimeTickEvent()) is None
    engine.executor.send_message.assert_not_awaited()
    engine.memory.persistent.last_considered_at = datetime.now() - timedelta(days=1)
    engine.state.last_proactive_at = datetime.now()
    assert engine.get_think_mode(TimeTickEvent()) is None


def test_history_preserves_heart_without_replaying_controls():
    parsed = Muika._parse_reply_tags(
        "<heart>Keep thinking.</heart>Hello<memory>A note.</memory>"
        '<agent>Read.</agent><state>{"mood":"happy"}</state><restart>'
    )
    assert parsed.context_reply == "<heart>Keep thinking.</heart>Hello"


def test_empty_reply_is_not_recorded_as_silence():
    """只有 <do_nothing> 才是沉默；标签-only 的空回复不能冒充沉默。"""
    parsed = Muika._parse_reply_tags("<heart>Only a thought.</heart><agent>Look it up.</agent>")

    assert parsed.clean_reply == ""
    assert "<do_nothing>" not in parsed.context_reply


async def test_failed_topic_delivery_does_not_consume_budget(engine):
    from muika.core.executor import SendReceipt
    from muika.core.topics import EventTopic

    topic = EventTopic(id="test-delivery", title="A thought", content="A detail", category="test", source="test")
    engine.topic_manager.get_next_topic = AsyncMock(return_value=topic)
    engine.brain.expand_topic = AsyncMock(return_value="A detail worth sharing.<timeout: 10min>")
    engine.executor.send_message.return_value = SendReceipt.FAILED
    await engine._run_topic_pipeline()
    engine.topic_manager.record_topic_used.assert_not_awaited()
    assert engine.state.active_topic is None
    engine.topic_manager.enqueue_event.assert_called_once_with(topic)
    assert engine._timeout_task is None
