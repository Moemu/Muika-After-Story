"""验证按自然日补做、空闲门控及失败重试。"""

from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from muika.config import mas_config
from muika.core.memory import MemoryManager
from muika.core.memory.models import DreamResult
from muika.core.memory.reasoning import MemoryReasoner
from muika.core.memory.reflection import ReflectionAgent
from muika.core.state import MuikaState
from muika.llm import ModelCompletions


@pytest.fixture
def reflection(redirect_get_session, monkeypatch):
    monkeypatch.setattr(mas_config, "enable_auto_reflection", True)
    state = MuikaState(last_interaction=datetime.now() - timedelta(minutes=5))
    memory = MemoryManager()
    reasoner = MagicMock(spec=MemoryReasoner)
    reasoner.dream = AsyncMock()
    return ReflectionAgent(reasoner, memory, state, MagicMock(send_message=AsyncMock()))


async def test_auto_dream_is_independent_of_self_modification(reflection, monkeypatch):
    monkeypatch.setattr(mas_config, "action_permission", "write")
    monkeypatch.setattr(mas_config, "enable_auto_reflection", True)
    for days in (3, 2):
        await reflection._memory.add_context(
            "muika", "A thought of my own", timestamp=datetime.now() - timedelta(days=days)
        )
    await reflection.maybe_reflect()
    assert [call.args[0] for call in reflection._reasoner.dream.await_args_list] == [
        date.today() - timedelta(days=3),
        date.today() - timedelta(days=2),
    ]


async def test_active_conversation_defers_dream(reflection):
    await reflection._memory.add_context("user", "Yesterday", timestamp=datetime.now() - timedelta(days=2))
    reflection._state.last_interaction = datetime.now()
    await reflection.maybe_reflect()
    reflection._reasoner.dream.assert_not_awaited()


async def test_failed_day_stops_progress_and_retries_without_repeating_completed_day(reflection):
    memory = reflection._memory
    first, second = date.today() - timedelta(days=3), date.today() - timedelta(days=2)
    for day in (first, second):
        await memory.add_context("muika", "An experience", timestamp=datetime.combine(day, datetime.min.time()))
    fail = True

    async def dream(day, memory):
        if day == second and fail:
            raise RuntimeError("model unavailable")
        materials = await memory.day_material(day)
        return await memory.save_dream(
            day, DreamResult(diary=f"My day {day}"), materials[-1].id, {f"experience:{item.id}" for item in materials}
        )

    reflection._reasoner.dream.side_effect = dream
    await reflection.maybe_reflect()
    await reflection.maybe_reflect()
    assert reflection._reasoner.dream.await_count == 2
    assert await memory.pending_days(datetime.now()) == [second]
    fail = False
    reflection._retry_after = None
    await reflection.maybe_reflect()
    assert [call.args[0] for call in reflection._reasoner.dream.await_args_list] == [first, second, second]
    assert await memory.pending_days(datetime.now()) == []


async def test_reflection_refreshes_its_named_model_without_action_config(
    monkeypatch, fake_llm_factory, redirect_get_session
):
    monkeypatch.setattr(mas_config, "enable_auto_reflection", True)
    monkeypatch.setattr(mas_config, "agent_model", "unavailable-action")
    monkeypatch.setattr(mas_config, "session_summarize_model", "diary")
    memory = MemoryManager()
    day = date.today() - timedelta(days=2)
    await memory.add_context("muika", "I read a poem.", timestamp=datetime.combine(day, datetime.min.time()))
    old_model = fake_llm_factory(error=RuntimeError("Old model is unavailable."))
    new_model = fake_llm_factory(
        response=ModelCompletions(text=DreamResult(diary="I thought about the poem.").model_dump_json())
    )
    new_model.config = old_model.config.model_copy(update={"context_window": 200000})
    configs = {"diary": new_model.config}
    monkeypatch.setattr("muika.core.memory.reasoning.get_model_config", configs.__getitem__)
    monkeypatch.setattr("muika.llm.loader.load_model", lambda config: new_model)
    state = MuikaState(last_interaction=datetime.now() - timedelta(minutes=5))
    reflection = ReflectionAgent(MemoryReasoner(old_model), memory, state, MagicMock(send_message=AsyncMock()))

    await reflection.maybe_reflect()

    diaries = await memory.recent_diaries(day)
    assert [diary.content for diary in diaries] == ["I thought about the poem."]
    assert old_model.requests == []
    assert new_model.requests[-1].purpose == "memory_dream"


@pytest.mark.parametrize("outcome", ["saved", "no-material", "model-error"])
async def test_manual_reflection_reports_result_while_auto_reflection_is_disabled(
    monkeypatch, fake_llm_factory, redirect_get_session, outcome
):
    monkeypatch.setattr(mas_config, "enable_auto_reflection", False)
    model = fake_llm_factory(
        response=ModelCompletions(text=DreamResult(diary="A quiet day.").model_dump_json()),
        error=RuntimeError("Model unavailable") if outcome == "model-error" else None,
    )
    monkeypatch.setattr("muika.core.memory.reasoning.get_model_config", lambda name: model.config)
    memory = MemoryManager()
    day = date.today()
    if outcome != "no-material":
        await memory.add_context("muika", "A quiet thought.")
    executor = MagicMock(send_message=AsyncMock())
    reflection = ReflectionAgent(MemoryReasoner(model), memory, MuikaState(), executor)

    if outcome == "model-error":
        with pytest.raises(RuntimeError, match="Model unavailable"):
            await reflection.force_reflect()
        executor.send_message.assert_awaited_once_with("[System] 日记暂未保存，素材仍在，稍后可以重试。")
        assert await memory.pending_days(datetime.now(), include_today=True) == [day]
    else:
        await reflection.force_reflect()
        message = "[System] 已整理 1 天日记。" if outcome == "saved" else "[System] 没有新的待整理素材。"
        executor.send_message.assert_awaited_once_with(message)
        assert [diary.content for diary in await memory.recent_diaries(day)] == (
            ["A quiet day."] if outcome == "saved" else []
        )
