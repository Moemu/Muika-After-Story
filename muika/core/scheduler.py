"""将内存中的定时提醒投递到主事件队列。"""

import asyncio
import json
import math
from collections.abc import Awaitable, Callable
from datetime import datetime
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import select

from muika.config import mas_config
from muika.database.db import get_session
from muika.database.orm_models import ExperienceORM, SyncStateORM

from .events import ScheduledTriggerEvent, ScheduledTriggerPayload


class Reminder(BaseModel):
    """保存提醒时间和已触发状态，不保存进程任务。"""

    id: str
    what: str
    when: float
    repeat: float | None = None
    pending: bool = True
    last_fired_at: float | None = None

    def trigger(self, when: float) -> ScheduledTriggerPayload:
        """为每次触发生成稳定来源，重复提醒的不同触发使用不同来源。"""
        source = "ipc:" + json.dumps(["#reminders", f"{self.id}:{when}"], separators=(",", ":"))
        scheduled_time = mas_config.to_player_time(datetime.fromtimestamp(when))
        return ScheduledTriggerPayload(scheduled_time.isoformat(), self.what, source)


class Scheduler:
    """管理单次和重复提醒，关闭时取消所有待执行任务。"""

    def __init__(self, event_queue: asyncio.Queue):
        self.event_queue = event_queue
        self._tasks: set[asyncio.Task] = set()
        self._closed = False
        self.persistent = False
        self.active = True
        self.relay_trigger: Callable[[ScheduledTriggerPayload], Awaitable[bool]] | None = None

    async def activate(self, active: bool) -> None:
        """暂停备用设备的提醒，接管时从本地历史恢复待触发提醒。"""
        self.active = active
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.persistent and active:
            async with get_session(record_activity=False) as db:
                reminders = [
                    Reminder.model_validate_json(row.payload)
                    for row in await db.scalars(select(SyncStateORM).where(SyncStateORM.key.like("reminder:%")))
                ]
                unobserved = []
                for reminder in reminders:
                    if reminder.last_fired_at is not None:
                        payload = reminder.trigger(reminder.last_fired_at)
                        if not await db.scalar(select(ExperienceORM.id).where(ExperienceORM.source == payload.source)):
                            unobserved.append(payload)
            for payload in unobserved:
                await self._emit(payload)
            for reminder in reminders:
                if reminder.pending:
                    self._arm(reminder)

    def _arm(self, reminder: Reminder) -> None:
        task = asyncio.create_task(self._run_reminder(reminder.id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _emit(self, payload: ScheduledTriggerPayload) -> None:
        if self.relay_trigger is None or not await self.relay_trigger(payload):
            await self.event_queue.put(ScheduledTriggerEvent(payload=payload))

    async def _run_reminder(self, identifier: str) -> None:
        """保存实际触发，再交给当前设备处理；交接后可恢复尚未观察的触发。"""
        while self.active:
            async with get_session(record_activity=False) as db:
                saved = await db.get(SyncStateORM, "reminder:" + identifier)
                if saved is None:
                    return
                reminder = Reminder.model_validate_json(saved.payload)
            if not reminder.pending:
                return
            await asyncio.sleep(max(0.0, reminder.when - datetime.now().timestamp()))
            async with get_session() as db:
                saved = await db.get(SyncStateORM, "reminder:" + identifier)
                if saved is None:
                    return
                current = Reminder.model_validate_json(saved.payload)
                if not current.pending:
                    return
                if current.when != reminder.when:
                    continue
                payload = current.trigger(current.when)
                current.last_fired_at = current.when
                current.pending = current.repeat is not None
                if current.repeat is not None:
                    intervals = max(1, math.floor((datetime.now().timestamp() - current.when) / current.repeat) + 1)
                    current.when += current.repeat * intervals
                saved.payload = current.model_dump_json()
            await self._emit(payload)

    async def schedule(
        self,
        event: str,
        *,
        trigger_in_seconds: float | None = None,
        trigger_at: str | None = None,
        repeat_interval_seconds: float | None = None,
    ) -> None:
        """校验提醒并创建任务。

        :param event: 交给 Muika 处理的提醒内容。
        :param trigger_in_seconds: 首次触发前的非负秒数。
        :param trigger_at: 首次触发的 ISO 时间，无时区时使用玩家时区。
        :param repeat_interval_seconds: 重复间隔，空值表示单次提醒。
        :raises ValueError: 内容或时间参数无效。
        :raises RuntimeError: 调度器已关闭。
        """
        if self._closed:
            raise RuntimeError("Scheduler is closed.")
        if not event.strip():
            raise ValueError("Event must not be empty.")
        if (trigger_in_seconds is None) == (trigger_at is None):
            raise ValueError("Provide exactly one of trigger_in_seconds and trigger_at.")
        if repeat_interval_seconds is not None:
            if not math.isfinite(repeat_interval_seconds) or repeat_interval_seconds <= 0:
                raise ValueError("Repeat interval must be finite and positive.")
        if trigger_at is not None:
            target = datetime.fromisoformat(trigger_at.replace("Z", "+00:00"))
            if target.tzinfo is None:
                target = target.replace(tzinfo=mas_config.player_timezone)
            delay = max(0.0, target.timestamp() - datetime.now().timestamp())
            when = trigger_at
        else:
            assert trigger_in_seconds is not None
            if not math.isfinite(trigger_in_seconds) or trigger_in_seconds < 0:
                raise ValueError("Delay must be finite and non-negative.")
            delay = trigger_in_seconds
            when = f"in {delay:g} seconds"

        if self.persistent:
            reminder = Reminder(
                id=uuid4().hex,
                what=event.strip(),
                when=datetime.now().timestamp() + delay,
                repeat=repeat_interval_seconds,
            )
            async with get_session() as db:
                db.add(SyncStateORM(key="reminder:" + reminder.id, payload=reminder.model_dump_json()))
            if self.active:
                self._arm(reminder)
            return
        payload = ScheduledTriggerPayload(when=when, what=event.strip())
        task = asyncio.create_task(self._wait_and_trigger(delay, payload, repeat_interval_seconds))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def close(self) -> None:
        """取消并等待所有提醒任务，禁止创建新提醒。"""
        self._closed = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _wait_and_trigger(
        self, delay: float, payload: ScheduledTriggerPayload, repeat_interval: float | None
    ) -> None:
        """按间隔投递事件，直到单次提醒完成或任务被取消。"""
        while True:
            await asyncio.sleep(delay)
            await self.event_queue.put(ScheduledTriggerEvent(payload=payload))
            if repeat_interval is None:
                return
            delay = repeat_interval
