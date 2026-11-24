"""验证提醒参数、真实投递和关闭行为。"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

import muika.core.actions.tools  # noqa: F401  工具注册依赖导入副作用
from muika.config import mas_config
from muika.core.executor import Executor
from muika.core.scheduler import Reminder, Scheduler
from muika.core.state import MuikaState
from muika.database.orm_models import SyncStateORM
from muika.llm._schema import ToolCall
from muika.llm.utils.tools import dispatch_tool
from muika.plugin.func_call import get_function_calls
from muika.plugin.func_call.context import tool_context


async def test_registered_tool_delivers_one_event():
    queue = asyncio.Queue()
    executor = Executor(queue, AsyncMock())
    with tool_context(MuikaState(), executor):
        report = await get_function_calls()["plan_future_event"].run(event="drink water", trigger_in_seconds=0)
        assert "scheduled" in report
        event = await asyncio.wait_for(queue.get(), 1)
        assert event.type == "scheduled_trigger"
        assert event.payload.what == "drink water"
        await executor.scheduler.close()
        assert queue.empty()
    await executor.scheduler.close()


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"trigger_at": "2026-09-05T12:00", "trigger_in_seconds": 1},
        {"trigger_in_seconds": -1},
        {"trigger_in_seconds": float("nan")},
        {"trigger_in_seconds": float("inf")},
        {"trigger_at": "tomorrow"},
        {"trigger_in_seconds": 0, "repeat_interval_seconds": 0},
        {"trigger_in_seconds": 0, "repeat_interval_seconds": -1},
        {"trigger_in_seconds": 0, "repeat_interval_seconds": float("inf")},
    ],
)
async def test_invalid_schedule_creates_no_event(kwargs):
    queue = asyncio.Queue()
    scheduler = Scheduler(queue)
    with pytest.raises(ValueError):
        await scheduler.schedule("reminder", **kwargs)
    await scheduler.close()
    assert queue.empty()


async def test_tool_reports_failure_without_scheduling():
    call = ToolCall(id="t", name="plan_future_event", arguments=json.dumps({"event": "test", "trigger_in_seconds": 0}))
    assert "Executor" in (await dispatch_tool(call, get_function_calls())).text
    executor = Executor(asyncio.Queue(), AsyncMock())
    with tool_context(MuikaState(), executor):
        assert "Cannot schedule" in await get_function_calls()["plan_future_event"].run(event=" ", trigger_in_seconds=0)
        await executor.scheduler.close()
        assert "Cannot schedule" in await get_function_calls()["plan_future_event"].run(
            event="test", trigger_in_seconds=0
        )
        assert executor.scheduler.event_queue.empty()
    await executor.scheduler.close()


async def test_repeating_event_stops_on_close():
    queue = asyncio.Queue()
    scheduler = Scheduler(queue)
    try:
        await scheduler.schedule("repeat", trigger_in_seconds=0, repeat_interval_seconds=0.01)
        first = await asyncio.wait_for(queue.get(), 1)
        second = await asyncio.wait_for(queue.get(), 1)
        assert first.payload.what == second.payload.what == "repeat"
        await scheduler.close()
        assert queue.empty()
        with pytest.raises(RuntimeError):
            await scheduler.schedule("late", trigger_in_seconds=0)
    finally:
        await scheduler.close()


@pytest.mark.parametrize("zone", [None, timezone.utc, timezone(timedelta(hours=8))])
async def test_absolute_time_uses_actual_instant(monkeypatch, zone):
    now = datetime(2026, 9, 5, 4, tzinfo=timezone.utc)
    target = (now + timedelta(seconds=30)).astimezone(zone)
    if zone is None:
        target = target.replace(tzinfo=None)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr("muika.core.scheduler.datetime", FixedClock)
    scheduler = Scheduler(asyncio.Queue())
    wait = AsyncMock()
    monkeypatch.setattr(scheduler, "_wait_and_trigger", wait)
    await scheduler.schedule("future", trigger_at=target.isoformat())
    await asyncio.sleep(0)
    assert wait.await_args.args[0] == 30
    await scheduler.close()


async def test_naive_absolute_reminder_in_player_timezone(monkeypatch, db_session, session_ctx_factory):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 23, 16, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(mas_config, "player_timezone", ZoneInfo("Asia/Shanghai"), raising=False)
    monkeypatch.setattr("muika.core.scheduler.datetime", FixedClock)
    monkeypatch.setattr("muika.core.scheduler.get_session", lambda: session_ctx_factory(db_session))
    scheduler = Scheduler(asyncio.Queue())
    scheduler.persistent = True
    await scheduler.activate(False)
    await scheduler.schedule("midnight reminder", trigger_at="2026-11-24T00:15:00")
    saved = Reminder.model_validate_json(await db_session.scalar(select(SyncStateORM.payload)))
    assert datetime.fromtimestamp(saved.when, timezone.utc) == datetime(2026, 11, 23, 16, 15, tzinfo=timezone.utc)
    await scheduler.close()


async def test_past_time_fires_immediately_and_future_is_cancelled():
    queue = asyncio.Queue()
    scheduler = Scheduler(queue)
    try:
        await scheduler.schedule("past", trigger_at="2000-01-01T00:00:00Z")
        assert (await asyncio.wait_for(queue.get(), 1)).payload.what == "past"
        await scheduler.schedule("future", trigger_in_seconds=3600)
        await scheduler.close()
        assert queue.empty()
    finally:
        await scheduler.close()
