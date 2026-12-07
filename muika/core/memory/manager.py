"""持久素材、事实账本、日记与持续状态。"""

from __future__ import annotations

import asyncio
import json
import re
import warnings
from bisect import bisect_left
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from muika.config import mas_config
from muika.database.crud import (
    diary_from_row,
    experience_from_row,
    fact_from_row,
    local_time,
)
from muika.database.db import get_session
from muika.database.orm_models import (
    ArchiveRecordORM,
    DiaryORM,
    ExperienceORM,
    FactORM,
    FactRecallORM,
    MemoryRecordORM,
    MemoryRuntimeORM,
)
from muika.llm._schema import ModelMessage, ModelRequest, ToolResult
from muika.llm.context import (
    COMPACT_TARGET,
    ContextOverflowWarning,
    estimate_tokens,
    input_budget,
    over_budget,
    request_tokens,
    split_text,
)
from muika.llm.utils.thought_processor import public_text
from muika.models import Resource
from muika.utils.logger import logger

from ..constants import (
    ACTIVITY_HISTORY_DAYS,
    ACTIVITY_MATCH_WINDOW,
    ACTIVITY_MIN_DAYS,
    ACTIVITY_MIN_MATCHING_DAYS,
    QUIET_END_HOUR,
    QUIET_START_HOUR,
    SESSION_IDLE_TIMEOUT,
)

if TYPE_CHECKING:
    from muika.llm import BaseLLM
    from muika.llm.context import CompactionModel

from .models import (
    Diary,
    DreamResult,
    DreamValidationError,
    Experience,
    Fact,
    Intention,
    MemoryCategory,
    MemoryQuery,
    MemorySnapshot,
    PersistentState,
    RecallHit,
    SessionState,
    SessionTurn,
    StateUpdate,
)

PROMPT_WORKING_SUMMARY_CHARS = 500
"""系统提示词中工作摘要的最大字符数上限。"""

PROMPT_FACT_LIMIT = 10
"""白天常驻事实的条数上限。"""

DIALOGUE_SUMMARY_INTERVAL = timedelta(minutes=5)
DIALOGUE_SUMMARY_MIN_TURNS = 6
REFLECTION_KINDS = ("user", "muika", "note")
"""可进入个人素材的经历类型：玩家消息、可见回复和她自己写下的笔记。"""

DIALOGUE_KINDS = ("user", "muika")
"""可进入对话摘要的经历类型；行动回执属于运行记录，不参与关系摘要。"""


def _activity_window(now: datetime) -> tuple[datetime, datetime]:
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return today - timedelta(days=ACTIVITY_HISTORY_DAYS), today


def _dialogue_activity_filter() -> ColumnElement[bool]:
    """筛选实际对话消息，排除仅供私有连续性使用的沉默记录。"""
    return and_(
        ExperienceORM.kind.in_(DIALOGUE_KINDS),
        or_(ExperienceORM.source.is_(None), ~ExperienceORM.source.startswith("silence:reply:")),
    )


def _visible_working_summary(summary: str) -> str:
    """按段落倒序保留最新上下文并限制在预算字符内，只作为读取投影不写回。

    当工作摘要超出字符预算时，优先保留时间顺序靠后的段落；若最新单段已超过预算
    （常见于未整理的历史长文本），截取其尾部作为迁移兜底；切点落在句中时从最近的
    完整句子开始，避免注入以半句开头的摘要。
    返回的文本仅用于提示词注入与材料组装，严禁写回快照或数据库。

    :param summary: 待展示或拼接的工作摘要原文。
    :return: 截断至预算上限内的摘要视图。
    """
    if len(summary) <= PROMPT_WORKING_SUMMARY_CHARS:
        return summary
    paragraphs = [p.strip() for p in summary.split("\n\n") if p.strip()]
    if not paragraphs:
        result = summary[-PROMPT_WORKING_SUMMARY_CHARS:]
    elif len(paragraphs[-1]) > PROMPT_WORKING_SUMMARY_CHARS:
        source = paragraphs[-1]
        start = len(source) - PROMPT_WORKING_SUMMARY_CHARS
        tail = source[start:]
        if start > 0 and source[start - 1] not in "。！？；!?;\n":
            first_end = min(
                (index for index in (tail.find(mark) for mark in "。！？；!?;\n") if index != -1),
                default=-1,
            )
            if 0 <= first_end < len(tail) // 2:
                tail = tail[first_end + 1 :].lstrip()
        result = tail
    else:
        selected: list[str] = []
        current_len = 0
        for p in reversed(paragraphs):
            needed = len(p) + (2 if selected else 0)
            if current_len + needed > PROMPT_WORKING_SUMMARY_CHARS:
                break
            selected.append(p)
            current_len += needed
        selected.reverse()
        result = "\n\n".join(selected)
    logger.debug(f"[Context] working summary clipped | raw={len(summary)} -> visible={len(result)}")
    return result


def _reflection_material_filter(kinds: tuple[str, ...] = REFLECTION_KINDS) -> ColumnElement[bool]:
    """按 *kinds* 筛选个人素材，并排除 IPC 传输回执。

    ``agent`` 类经历保存工具结果、任务报告、节点协调和重启回执，属于运行记录：
    进入日记或对话摘要会把内部执行细节变成她的记忆。ipc 来源的 ``note`` 是适配器
    事件回执，同样排除；但玩家消息本身也带 ipc 来源，必须保留。
    """
    return and_(
        ExperienceORM.kind.in_(kinds),
        or_(ExperienceORM.kind != "note", ExperienceORM.source.is_(None), ~ExperienceORM.source.like("ipc:%")),
    )


def _best_diary_per_day(rows: Iterable[DiaryORM]) -> dict[str, DiaryORM]:
    """同一天的多份 dream 副本只保留覆盖最完整的一份，并列时取较新的主键。"""
    best: dict[str, DiaryORM] = {}
    for row in rows:
        current = best.get(row.day)
        if current is None or (row.covered_through, row.id) > (current.covered_through, current.id):
            best[row.day] = row
    return best


class MemoryManager:
    """协调记忆事务和有预算的工作视图。"""

    def __init__(self) -> None:
        self.recent_turns: deque[SessionTurn] = deque()
        self.last_dialogue_at: datetime | None = None
        self._dialogue_times: list[tuple[datetime, str]] = []
        self.facts: dict[int, Fact] = {}
        self.snapshot = MemorySnapshot()
        self._lock = asyncio.Lock()
        self._context_lock = asyncio.Lock()
        self._last_summary_attempt = datetime.now()

    @property
    def session(self) -> SessionState:
        return self.snapshot.session

    @property
    def persistent(self) -> PersistentState:
        return self.snapshot.state

    @property
    def has_history(self) -> bool:
        return self.snapshot.first_interaction_at is not None or bool(self.facts)

    def can_initiate_at(self, now: datetime) -> bool:
        """按玩家时区和历史独立开场，判断是否适合主动发起对话。"""
        now = mas_config.to_player_time(now)
        if QUIET_END_HOUR <= now.hour < QUIET_START_HOUR:
            return True
        start, today = _activity_window(now)
        context_start = start - timedelta(seconds=SESSION_IDLE_TIMEOUT)
        active_days = set()
        matching_days = set()
        previous: datetime | None = None
        day_seconds = timedelta(days=1).total_seconds()
        for stamp, kind in self._dialogue_times:
            player_stamp = mas_config.to_player_time(stamp)
            if not context_start <= player_stamp < today:
                continue
            if kind == "user" and player_stamp >= start:
                active_days.add(player_stamp.date())
                if previous is None or (stamp - previous).total_seconds() >= SESSION_IDLE_TIMEOUT:
                    distance = (player_stamp - now).total_seconds() % day_seconds
                    if min(distance, day_seconds - distance) <= ACTIVITY_MATCH_WINDOW:
                        matching_days.add(player_stamp.date())
            previous = stamp
        return len(active_days) >= ACTIVITY_MIN_DAYS and len(matching_days) >= ACTIVITY_MIN_MATCHING_DAYS

    def hour_active_rate(self, hour: int, days: int = ACTIVITY_HISTORY_DAYS) -> bool:
        """判断玩家在最近 *days* 天的该小时是否活跃；无历史记录时允许问候。"""
        if not self._dialogue_times:
            return True
        since = datetime.now() - timedelta(days=days)
        return any(
            kind == "user" and stamp >= since and mas_config.to_player_time(stamp).hour == hour
            for stamp, kind in self._dialogue_times
        )

    async def _save_snapshot(self, db: AsyncSession, snapshot: MemorySnapshot) -> None:
        await db.merge(MemoryRuntimeORM(id=1, payload=snapshot.model_dump_json()))

    async def load(self, *, record_activity: bool = True) -> None:
        """恢复快照及未被工作摘要覆盖的对话；失败时保留当前状态。"""
        async with self._context_lock, self._lock:
            async with get_session(record_activity=record_activity) as db:
                saved = await db.get(MemoryRuntimeORM, 1)
                snapshot = MemorySnapshot.model_validate_json(saved.payload) if saved else MemorySnapshot()
                if not snapshot.legacy_imported:
                    await self._import_legacy(db, snapshot)
                facts = {
                    row.id: fact_from_row(row)
                    for row in await db.scalars(select(FactORM).where(FactORM.active.is_(True)))
                }
                if not snapshot.working_summary:
                    snapshot.summary_through = 0
                rows = await db.scalars(
                    select(ExperienceORM)
                    .where(
                        ExperienceORM.session_id.in_([snapshot.session.session_id, *snapshot.resume_sessions]),
                        ExperienceORM.kind.in_(["user", "muika", "agent"]),
                        ExperienceORM.id > snapshot.summary_through,
                    )
                    .order_by(ExperienceORM.id)
                )
                recent_turns = deque(self._turn(row) for row in rows)
                snapshot.session.is_first_session = snapshot.first_interaction_at is None and not facts
                last_dialogue_at = await db.scalar(
                    select(func.max(ExperienceORM.occurred_at)).where(
                        ExperienceORM.session_id.in_([snapshot.session.session_id, *snapshot.resume_sessions]),
                        _dialogue_activity_filter(),
                    )
                )
                start, _ = _activity_window(mas_config.to_player_time(datetime.now()))
                cutoff = local_time((start - timedelta(seconds=SESSION_IDLE_TIMEOUT)).isoformat())
                dialogue_times = sorted(
                    {
                        (local_time(stamp), kind)
                        for stamp, kind in await db.execute(
                            select(ExperienceORM.occurred_at, ExperienceORM.kind).where(
                                _dialogue_activity_filter(), ExperienceORM.occurred_at >= cutoff.isoformat()
                            )
                        )
                    }
                )
                await self._save_snapshot(db, snapshot)
            self.snapshot, self.facts = snapshot, facts
            self._dialogue_times = dialogue_times
            self.last_dialogue_at = local_time(last_dialogue_at) if last_dialogue_at else None
            self.recent_turns = recent_turns
            logger.debug(
                f"[Memory] Working context restored | session={snapshot.session.session_id[:8]} "
                f"turns={len(recent_turns)} summary_through={snapshot.summary_through}"
            )

    async def contains_source(self, source: str) -> bool:
        """检查同一外部事件是否已成为本地经历。"""
        async with get_session(record_activity=False) as db:
            return await db.scalar(select(ExperienceORM.id).where(ExperienceORM.source == source)) is not None

    async def _import_legacy(self, db: AsyncSession, snapshot: MemorySnapshot) -> None:
        now = datetime.now().isoformat()
        for row in await db.scalars(select(MemoryRecordORM).order_by(MemoryRecordORM.updated_at, MemoryRecordORM.id)):
            if row.key in {"first_conversation_time", "self_reflection_last_at"}:
                try:
                    if row.key == "first_conversation_time":
                        snapshot.first_interaction_at = local_time(row.value)
                    else:
                        snapshot.last_dream_at = local_time(row.value)
                except ValueError:
                    pass
                continue
            material = ExperienceORM(
                session_id="legacy",
                kind="legacy",
                content=row.value,
                occurred_at=local_time(row.updated_at).isoformat(),
                source=f"legacy_memory:{row.id}",
                resources="[]",
            )
            db.add(material)
            await db.flush()
            if row.layer not in {"core", "preference"}:
                continue
            existing = await db.scalar(
                select(FactORM).where(
                    FactORM.category == row.category, FactORM.key == row.key, FactORM.active.is_(True)
                )
            )
            if existing is not None:
                existing.active = False
            db.add(
                FactORM(
                    category=row.category,
                    key=row.key,
                    value=row.value,
                    active=True,
                    forgotten=False,
                    source_refs=json.dumps([f"experience:{material.id}"]),
                    weight=1.0,
                    weight_at=now,
                    observed_at=local_time(row.updated_at).isoformat(),
                    last_recalled_at=local_time(row.updated_at).isoformat(),
                    created_at=row.created_at,
                )
            )
        for row in await db.scalars(select(ArchiveRecordORM).order_by(ArchiveRecordORM.period_start)):
            db.add(
                DiaryORM(
                    source=f"legacy_archive:{row.id}",
                    day=row.period_start[:10],
                    content=row.summary,
                    source_refs="[]",
                    covered_through=0,
                    created_at=row.created_at,
                )
            )
            if snapshot.first_interaction_at is None:
                snapshot.first_interaction_at = local_time(row.period_start)
        snapshot.legacy_imported = True

    @staticmethod
    def _turn(row: ExperienceORM) -> SessionTurn:
        role: Literal["user", "muika", "agent"] = (
            "user" if row.kind == "user" else "muika" if row.kind == "muika" else "agent"
        )
        return SessionTurn(
            role,
            row.content,
            local_time(row.occurred_at),
            [Resource(**item) for item in json.loads(row.resources)],
            row.id,
        )

    def _preserve_resources(self, resources: list[Resource]) -> list[Resource]:
        saved = []
        for resource in resources:
            directory = mas_config.data_dir.resolve() / "memory_resources"
            directory.mkdir(parents=True, exist_ok=True)
            if resource.path:
                path = Path(resource.path).resolve()
                content = path.read_bytes()
            elif isinstance(resource.raw, bytes):
                content = resource.raw
            elif resource.raw is not None:
                content = resource.raw.getvalue()
            else:
                raise ValueError("A memory resource needs local content before recording")
            target = directory / (uuid4().hex + (resource.extension or ".bin"))
            target.write_bytes(content)
            saved.append(Resource(type=resource.type, path=str(target), url=resource.url, mimetype=resource.mimetype))
        return saved

    async def add_context(
        self,
        role: Literal["user", "muika", "agent"],
        content: str,
        resources: list[Resource] | None = None,
        *,
        timestamp: datetime | None = None,
        source: str | None = None,
    ) -> int:
        """落库后添加工作上下文，不按条数删除原文。"""
        return await self.add_material(role, content, timestamp=timestamp, resources=resources, source=source)

    async def add_material(
        self,
        kind: Literal["user", "muika", "agent", "note", "state", "legacy"],
        content: str,
        *,
        timestamp: datetime | None = None,
        resources: list[Resource] | None = None,
        source: str | None = None,
    ) -> int:
        """追加素材；来源标识防止事件重投产生重复记录。"""
        now = local_time((timestamp or datetime.now()).isoformat())
        spoken = public_text(content) if kind == "muika" else content
        if kind == "muika":
            explicit_silence = "<do_nothing>" in content
            hearts = re.findall(r"<heart\s*>(.*?)</heart\s*>", content, flags=re.S | re.I)
            content = "".join(f"<heart>{text}</heart>" for text in hearts) + spoken
            if explicit_silence and not spoken:
                content += "<do_nothing>"
                source = source or f"silence:reply:{uuid4().hex}"
        elif kind in {"agent", "note"}:
            content = public_text(content)
        async with self._lock:
            snapshot = self.snapshot.model_copy(deep=True)
            async with get_session() as db:
                if source:
                    existing = await db.scalar(select(ExperienceORM).where(ExperienceORM.source == source))
                    if existing is not None:
                        return existing.id
                refs = self._preserve_resources(resources or [])
                row = ExperienceORM(
                    session_id=self.session.session_id,
                    kind=kind,
                    content=content,
                    occurred_at=now.isoformat(),
                    resources=json.dumps([r.to_dict() for r in refs]),
                    source=source,
                )
                db.add(row)
                await db.flush()
                if kind in DIALOGUE_KINDS and spoken and snapshot.first_interaction_at is None:
                    snapshot.first_interaction_at = now
                await self._save_snapshot(db, snapshot)
                turn = self._turn(row) if kind in {"user", "muika", "agent"} else None
                row_id = row.id
            self.snapshot = snapshot
            if kind in DIALOGUE_KINDS and spoken:
                self.last_dialogue_at = max(self.last_dialogue_at, now) if self.last_dialogue_at else now
                start, _ = _activity_window(mas_config.to_player_time(datetime.now()))
                cutoff = local_time((start - timedelta(seconds=SESSION_IDLE_TIMEOUT)).isoformat())
                self._dialogue_times = [(stamp, role) for stamp, role in self._dialogue_times if stamp >= cutoff]
                if now >= cutoff:
                    entry = (now, kind)
                    index = bisect_left(self._dialogue_times, entry)
                    if index == len(self._dialogue_times) or self._dialogue_times[index] != entry:
                        self._dialogue_times.insert(index, entry)
            if turn is not None:
                self.recent_turns.append(turn)
            return row_id

    async def new_session(self) -> None:
        """开始新会话，保留经历和持续状态。"""
        async with self._lock:
            snapshot = self.snapshot.model_copy(deep=True)
            snapshot.session = SessionState(is_first_session=not self.has_history)
            snapshot.resume_sessions = []
            snapshot.working_summary, snapshot.summary_through = snapshot.latest_dialogue_summary, 0
            async with get_session() as db:
                await self._save_snapshot(db, snapshot)
            self.snapshot = snapshot
            self.recent_turns.clear()
            self.last_dialogue_at = None

    async def summarize_dialogue(self, model: "BaseLLM", *, force: bool = False) -> bool:
        """定期或在结束前保存关系摘要，失败时保留已有摘要及原文。"""
        async with self._context_lock:
            now = datetime.now()
            if not force and now - self._last_summary_attempt < DIALOGUE_SUMMARY_INTERVAL:
                return False
            self._last_summary_attempt = now
            session_id = self.session.session_id
            async with get_session(record_activity=False) as db:
                rows = await db.scalars(
                    select(ExperienceORM)
                    .where(
                        ExperienceORM.session_id.in_([session_id, *self.snapshot.resume_sessions]),
                        ExperienceORM.id > self.snapshot.dialogue_summary_through,
                        _reflection_material_filter(DIALOGUE_KINDS),
                    )
                    .order_by(ExperienceORM.id)
                )
                turns = [self._turn(row) for row in rows]
            if not turns or not any(turn.role in {"user", "muika"} for turn in turns):
                return False
            if not force and len(turns) < DIALOGUE_SUMMARY_MIN_TURNS:
                return False
            hook_chars = PROMPT_WORKING_SUMMARY_CHARS * 3 // 10
            active_chars = PROMPT_WORKING_SUMMARY_CHARS - hook_chars
            system = (
                "Summarize Muika's recent context for her ongoing companionship with the player. "
                f"Keep the summary strictly within {PROMPT_WORKING_SUMMARY_CHARS} characters (Chinese). "
                "Output in chronological order, with the newest context at the very end. "
                "1. Topic Anchors: Do not retell stories, quote long philosophical reflections, "
                "or explain background logic. Name the topic, the personal meaning, and stop. "
                "2. Track Unreplied Initiatives (highest priority): If Muika proactively shared a thought "
                "or topic and the player has not replied yet, record it as a one-sentence pending hook "
                "(e.g. 'Muika 主动分享了...，沐沐尚未回复'). "
                "3. Fact Hand-off: Once an objective fact or decision is established, state the conclusion "
                "in a few words; leave details to long-term memory. "
                "4. Fade Out Closed Topics: Discard older, resolved casual banter from previous sessions. "
                "Focus on what is active, unresolved, or emotionally lingering right now. "
                "5. Structure: Write 1-2 concise paragraphs. "
                f"Up to {hook_chars} characters for pending/unreplied hooks, "
                f"up to {active_chars} characters for recent active flow. Without markdown headers."
            )
            transcript = (
                self.snapshot.latest_dialogue_summary
                + "\n"
                + "\n".join(f"[{turn.timestamp.isoformat()} | {turn.role}] {turn.content}" for turn in turns)
            )
            capacity = int(input_budget(model.config) * 0.6) - estimate_tokens(system) - 128
            try:
                parts = []
                for chunk in split_text(transcript, capacity):
                    response = await model.ask(ModelRequest(prompt=chunk, system=system, purpose="dialogue_summary"))
                    parts.append(public_text(response.require_content()))
                summary = "\n".join(parts).strip()
                if not summary or estimate_tokens(summary) > input_budget(model.config) * 0.25:
                    raise ValueError("The dialogue summary is empty or exceeds its budget")
                async with self._lock:
                    if self.session.session_id != session_id:
                        return False
                    snapshot = self.snapshot.model_copy(deep=True)
                    snapshot.latest_dialogue_summary = summary
                    snapshot.dialogue_summary_at = now
                    snapshot.dialogue_summary_through = turns[-1].id
                    async with get_session() as db:
                        await self._save_snapshot(db, snapshot)
                    self.snapshot = snapshot
                logger.info(f"[Memory] Saved dialogue summary | turns={len(turns)} characters={len(summary)}")
                return True
            except Exception as exc:
                logger.warning(f"[Memory] Dialogue summary failed: {type(exc).__name__}")
                logger.debug(f"[Memory] Dialogue summary error: {exc}")
                return False

    def _rank_prompt_facts(self, now: datetime, limit: int) -> list[Fact]:
        """按心愿关联、类别覆盖和回顾权重挑选白天常驻事实。"""
        scored = sorted(
            self.facts.values(), key=lambda fact: (fact.score(now), fact.last_recalled_at, -fact.id), reverse=True
        )
        linked_refs = {
            ref
            for intention in self.snapshot.state.intentions
            if intention.status not in {"resolved", "abandoned"}
            for ref in intention.source_refs
        }
        selected: dict[int, Fact] = {}
        for fact in scored:
            if len(selected) >= limit // 3:
                break
            if set(fact.source_refs) & linked_refs:
                selected[fact.id] = fact
        for category in MemoryCategory:
            if len(selected) >= limit:
                break
            quota = next((item for item in scored if item.category == category and item.id not in selected), None)
            if quota is not None:
                selected[quota.id] = quota
        for fact in scored:
            if len(selected) >= limit:
                break
            selected.setdefault(fact.id, fact)
        return [fact for fact in scored if fact.id in selected]

    def get_memory_prompt(self, budget: int = 2048) -> str:
        """在预算内提供关系日期及按心愿关联、类别覆盖与回顾权重挑选的事实正文。

        编号与键供夜间整理引用，白天模型不需要，注入它们只会挤占预算。
        """
        metadata: list[str] = []
        if self.snapshot.first_interaction_at is not None:
            line = (
                f"[Relationship history] Earliest known interaction with Master: {self.snapshot.first_interaction_at}"
            )
            if estimate_tokens(line) <= budget:
                metadata.append(line)
        lines: list[str] = []
        for record in self._rank_prompt_facts(datetime.now(), PROMPT_FACT_LIMIT):
            line = f"- {record.value}"
            if estimate_tokens("\n".join(metadata + lines + [line])) > budget:
                continue
            lines.append(line)
        return "\n".join(metadata + lines)

    @staticmethod
    def _apply_state(
        state: PersistentState, update: StateUpdate, now: datetime, cutoff: datetime | None = None
    ) -> None:
        if update.mood is not None and (
            cutoff is None or state.mood_updated_at is None or state.mood_updated_at <= cutoff
        ):
            state.mood, state.reason, state.mood_updated_at = update.mood, update.reason, now
        by_id = {item.id: item for item in state.intentions}
        for change in update.intentions:
            previous = by_id.get(change.id)
            if previous is not None and cutoff is not None and previous.updated_at > cutoff:
                continue
            description = change.description or (previous.description if previous else None)
            if not description:
                logger.warning(f"[Memory] Dropped intention entry without description | id={change.id}")
                continue
            status = change.status or (previous.status if previous else "open")
            if status in {"acting", "awaiting_feedback"}:
                # acting/awaiting_feedback 由真实任务结果写入，模型声明不生效。
                status = previous.status if previous else "open"
            item = Intention(
                id=change.id,
                description=description,
                status=status,
                source_refs=change.source_refs or (previous.source_refs if previous else []),
            )
            item.updated_at = now
            item.task_id = previous.task_id if previous else None
            by_id[item.id] = item
        state.intentions = list(by_id.values())

    async def update_state(self, update: StateUpdate) -> None:
        """原子保存白天情绪及素材，保留真实任务关联。"""
        async with self._lock:
            snapshot = self.snapshot.model_copy(deep=True)
            now = datetime.now()
            self._apply_state(snapshot.state, update, now)
            async with get_session() as db:
                db.add(
                    ExperienceORM(
                        session_id=self.session.session_id,
                        kind="state",
                        content=update.model_dump_json(),
                        occurred_at=now.isoformat(),
                        resources="[]",
                    )
                )
                await self._save_snapshot(db, snapshot)
            self.snapshot = snapshot

    async def mark_considered(self) -> None:
        async with self._lock:
            snapshot = self.snapshot.model_copy(deep=True)
            snapshot.state.last_considered_at = datetime.now()
            async with get_session() as db:
                await self._save_snapshot(db, snapshot)
            self.snapshot = snapshot

    async def link_intention(self, intention_id: str, task_id: str) -> None:
        """记录真实任务关联，防止同一意愿再次派发。"""
        async with self._lock:
            snapshot = self.snapshot.model_copy(deep=True)
            item = next((i for i in snapshot.state.intentions if i.id == intention_id), None)
            if item is not None and item.task_id == task_id:
                return
            if item is None or item.task_id is not None or item.status != "open":
                raise ValueError("The intention is missing, resolved or already linked to a task")
            item.task_id, item.status, item.updated_at = task_id, "acting", datetime.now()
            async with get_session() as db:
                await self._save_snapshot(db, snapshot)
            self.snapshot = snapshot

    async def record_task_result(self, task_id: str, status: str) -> None:
        async with self._lock:
            snapshot = self.snapshot.model_copy(deep=True)
            for item in snapshot.state.intentions:
                if item.task_id == task_id and item.status not in {"resolved", "abandoned"}:
                    item.status = "awaiting_feedback" if status == "completed" else "open"
                    if status == "cancelled":
                        item.task_id = None
                    item.updated_at = datetime.now()
            async with get_session() as db:
                await self._save_snapshot(db, snapshot)
            self.snapshot = snapshot

    async def forget_memory(self, category: MemoryCategory, key: str) -> None:
        """撤下事实并保留遗忘标记，避免自动重新导入。"""
        async with self._lock:
            async with get_session() as db:
                rows = list(
                    await db.scalars(select(FactORM).where(FactORM.category == category.value, FactORM.key == key))
                )
                for row in rows:
                    row.active, row.forgotten = False, True
                ids = {row.id for row in rows}
            self.facts = {key: fact for key, fact in self.facts.items() if key not in ids}

    async def _dream_coverage_rows(self, db: AsyncSession, *, day: str | None = None) -> dict[str, int]:
        """按日汇总所有 Core 的 dream 日记覆盖进度。

        同一天可能并存本节点日记与 ``{origin}:dream:`` 前缀的同步日记；覆盖判定取各份
        日记的最大 ``covered_through``，先跨边界的节点做完即可止住另一节点。
        """
        statement = select(DiaryORM.day, DiaryORM.covered_through).where(DiaryORM.source.contains("dream:"))
        if day is not None:
            statement = statement.where(DiaryORM.day == day)
        coverage: dict[str, int] = {}
        for day_key, covered in (await db.execute(statement)).all():
            coverage[day_key] = max(coverage.get(day_key, 0), covered)
        return coverage

    async def dream_coverage(self, day: date) -> int:
        """该自然日在所有 Core dream 日记中的最大覆盖进度。"""
        async with get_session() as db:
            return (await self._dream_coverage_rows(db, day=day.isoformat())).get(day.isoformat(), 0)

    async def pending_days(self, now: datetime, *, include_today: bool = False) -> list[date]:
        cutoff = now.date() if include_today or now.hour >= 5 else now.date() - timedelta(days=1)
        async with get_session() as db:
            days = (
                await db.execute(
                    select(func.substr(ExperienceORM.occurred_at, 1, 10), func.max(ExperienceORM.id))
                    .where(
                        _reflection_material_filter(),
                    )
                    .group_by(func.substr(ExperienceORM.occurred_at, 1, 10))
                )
            ).all()
            diaries = await self._dream_coverage_rows(db)
        return sorted(
            date.fromisoformat(day)
            for day, latest in days
            if (date.fromisoformat(day) <= cutoff if include_today else date.fromisoformat(day) < cutoff)
            and latest > diaries.get(day, 0)
        )

    async def absence_activity(self, since: datetime, until: datetime) -> tuple[int, int] | None:
        """统计 (since, until) 之间她发出与玩家发来的消息数；查询失败返回 None（未知，不伪造事实）。"""
        try:
            return await self._absence_activity(since, until)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[Memory] Absence activity unavailable: {type(exc).__name__}")
            return None

    async def _absence_activity(self, since: datetime, until: datetime) -> tuple[int, int]:
        # occurred_at 是 T 分隔的 ISO 文本；必须用同一格式的字符串比较，绑定 datetime 会错位一天
        start = since.isoformat()
        end = until.isoformat()
        async with get_session() as db:
            hers = await db.scalar(
                select(func.count(ExperienceORM.id)).where(
                    ExperienceORM.kind == "muika",
                    _dialogue_activity_filter(),
                    ExperienceORM.occurred_at > start,
                    ExperienceORM.occurred_at < end,
                )
            )
            his = await db.scalar(
                select(func.count(ExperienceORM.id)).where(
                    ExperienceORM.kind == "user",
                    ExperienceORM.occurred_at > start,
                    ExperienceORM.occurred_at < end,
                )
            )
        return int(hers or 0), int(his or 0)

    async def last_user_message_at(self) -> datetime | None:
        """返回玩家最近一条消息的时间（跨会话，含已结束的会话）。"""
        async with get_session(record_activity=False) as db:
            stamp = await db.scalar(select(func.max(ExperienceORM.occurred_at)).where(ExperienceORM.kind == "user"))
        return local_time(stamp) if stamp else None

    async def recent_notes(self, limit: int = 2, days: int = 14) -> list[str]:
        """返回最近她在 <memory> 里写给自己的笔记（截断），用于跨会话的情绪残留。"""
        try:
            return await self._recent_notes(limit, days)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[Memory] Recent notes unavailable: {type(exc).__name__}")
            return []

    async def _recent_notes(self, limit: int, days: int) -> list[str]:
        since = (datetime.now() - timedelta(days=days)).isoformat()
        async with get_session() as db:
            rows = await db.scalars(
                select(ExperienceORM)
                .where(
                    ExperienceORM.kind == "note",
                    ExperienceORM.occurred_at >= since,
                    or_(
                        ExperienceORM.source.is_(None),
                        and_(
                            ExperienceORM.source.not_like("silence:%"),
                            ExperienceORM.source.not_like("ipc:%"),
                            ExperienceORM.source.not_like("plugin-reload:%"),
                        ),
                    ),
                )
                .order_by(ExperienceORM.occurred_at.desc(), ExperienceORM.id.desc())
                .limit(limit)
            )
            return [" ".join(row.content.split())[:160] for row in rows if row.content.strip()]

    async def record_silence(self, event_type: str) -> None:
        """记录一次主动选择的沉默（供复算）；不作为她的笔记注入上下文。"""
        try:
            await self.add_material(
                "note",
                f"Muika chose silence on {event_type}.",
                source=f"silence:{event_type}:{uuid4().hex[:8]}",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[Memory] Silence record unavailable: {type(exc).__name__}")

    async def silence_count(self, since: datetime | None = None) -> int:
        """统计已记录的沉默次数（可按起始时间过滤）。"""
        start = (since or datetime.min).isoformat()
        async with get_session() as db:
            return int(
                await db.scalar(
                    select(func.count(ExperienceORM.id)).where(
                        ExperienceORM.kind == "note",
                        ExperienceORM.source.like("silence:%"),
                        ExperienceORM.occurred_at >= start,
                    )
                )
                or 0
            )

    async def day_material(self, day: date) -> list[Experience]:
        async with get_session() as db:
            rows = await db.scalars(
                select(ExperienceORM)
                .where(
                    ExperienceORM.occurred_at >= day.isoformat(),
                    ExperienceORM.occurred_at < (day + timedelta(days=1)).isoformat(),
                    _reflection_material_filter(),
                )
                .order_by(ExperienceORM.occurred_at, ExperienceORM.id)
            )
            return [experience_from_row(row) for row in rows]

    async def recent_diaries(self, before: date, limit: int = 5, *, record_activity: bool = True) -> list[Diary]:
        """按日期读取最近日记；同一天的多份 dream 副本只返回覆盖最完整的一份。"""
        async with get_session(record_activity=record_activity) as db:
            days = (
                await db.scalars(
                    select(DiaryORM.day)
                    .where(DiaryORM.day <= before.isoformat())
                    .group_by(DiaryORM.day)
                    .order_by(DiaryORM.day.desc())
                    .limit(limit)
                )
            ).all()
            rows = await db.scalars(
                select(DiaryORM).where(DiaryORM.day.in_(days)).order_by(DiaryORM.day.desc(), DiaryORM.id.desc())
            )
            best = _best_diary_per_day(rows)
            return [diary_from_row(best[key]) for key in days if key in best]

    async def visible_diary(self, diary_id: int, before: date) -> Diary | None:
        """读取指定日记，使用目录的日期和副本规则。"""
        async with get_session(record_activity=False) as db:
            row = await db.get(DiaryORM, diary_id)
            if row is None or row.day > before.isoformat():
                return None
            copies = await db.scalars(select(DiaryORM).where(DiaryORM.day == row.day))
            best = _best_diary_per_day(copies).get(row.day)
            return diary_from_row(best) if best is not None and best.id == diary_id else None

    async def save_dream(self, day: date, result: DreamResult, through: int, allowed_refs: set[str]) -> bool:
        """在同一事务提交日记、事实强化、状态和素材进度。"""
        references = {f"tension_source_refs[{i}]": ref for i, ref in enumerate(result.tension_source_refs)}
        references.update({f"recalled_fact_ids[{i}]": f"fact:{ref}" for i, ref in enumerate(result.recalled_fact_ids)})
        for i, fact in enumerate(result.facts):
            references.update({f"facts[{i}].source_refs[{j}]": ref for j, ref in enumerate(fact.source_refs)})
            references.update({f"facts[{i}].supersedes[{j}]": f"fact:{ref}" for j, ref in enumerate(fact.supersedes)})
        for i, item in enumerate(result.retractions):
            references[f"retractions[{i}].fact_id"] = f"fact:{item.fact_id}"
            references.update({f"retractions[{i}].source_refs[{j}]": ref for j, ref in enumerate(item.source_refs)})
        if result.state_update is not None:
            for i, intention in enumerate(result.state_update.intentions):
                references.update(
                    {
                        f"state_update.intentions[{i}].source_refs[{j}]": ref
                        for j, ref in enumerate(intention.source_refs)
                    }
                )
        unsupported = {path: ref for path, ref in references.items() if ref not in allowed_refs}
        if unsupported:
            raise DreamValidationError(f"Dream references material that was not supplied: {unsupported}")
        if result.dissonance_delta and (not result.tension_source_refs or not result.tension_reason):
            raise DreamValidationError("A tension change requires source material and a reason")
        keys = [(item.category, item.key) for item in result.facts]
        if len(keys) != len(set(keys)):
            raise DreamValidationError("The dream contains conflicting updates for the same fact key")
        async with self._lock:
            snapshot = self.snapshot.model_copy(deep=True)
            now, day_end = datetime.now(), datetime.combine(day, time.max)
            async with get_session() as db:
                coverage = (await self._dream_coverage_rows(db, day=day.isoformat())).get(day.isoformat(), 0)
                if coverage >= through:
                    return False
                previous_through = coverage
                diary = await db.scalar(select(DiaryORM).where(DiaryORM.source == f"dream:{day}"))
                if diary is None:
                    diary = DiaryORM(source=f"dream:{day}", day=day.isoformat(), created_at=now.isoformat())
                    db.add(diary)
                diary.content, diary.covered_through = public_text(result.diary), through
                if not diary.content:
                    raise DreamValidationError("The dream contained no diary text")
                diary.source_refs = json.dumps(sorted(allowed_refs))
                evidence = list(
                    await db.scalars(
                        select(ExperienceORM).where(
                            ExperienceORM.id <= through,
                            ExperienceORM.occurred_at >= day.isoformat(),
                            ExperienceORM.occurred_at < (day + timedelta(days=1)).isoformat(),
                        )
                    )
                )
                day_refs = {f"experience:{item.id}" for item in evidence}
                evidence_dates = {f"experience:{item.id}": local_time(item.occurred_at) for item in evidence}
                new_refs = {f"experience:{item.id}" for item in evidence if item.id > previous_through}
                if result.dissonance_delta and not set(result.tension_source_refs) & new_refs:
                    raise DreamValidationError("A tension change needs new evidence from this diary day")
                if result.relief == "positive_feedback" and not any(
                    item.kind == "user" and f"experience:{item.id}" in result.tension_source_refs for item in evidence
                ):
                    raise DreamValidationError("Positive feedback requires a user experience reference")
                for item in result.retractions:
                    if not set(item.source_refs) & day_refs:
                        raise DreamValidationError("Fact retraction requires new source evidence")
                    retired = await db.get(FactORM, item.fact_id)
                    observed = max(evidence_dates[ref] for ref in item.source_refs if ref in evidence_dates)
                    if retired is not None and local_time(retired.observed_at) <= observed:
                        retired.active = False
                recalled = set(result.recalled_fact_ids)
                for change in result.facts:
                    new_evidence = bool(set(change.source_refs) & day_refs)
                    observed = max(
                        (evidence_dates[ref] for ref in change.source_refs if ref in evidence_dates), default=day_end
                    )
                    if not new_evidence:
                        equivalents = [await db.get(FactORM, fact_id) for fact_id in change.supersedes]
                        if not equivalents or not all(
                            item is not None
                            and item.active
                            and item.category == change.category.value
                            and item.value == change.value
                            and f"fact:{item.id}" in change.source_refs
                            for item in equivalents
                        ):
                            raise DreamValidationError(
                                "Fact updates require new evidence or equivalent source facts to consolidate"
                            )
                    rows = list(
                        await db.scalars(
                            select(FactORM).where(FactORM.category == change.category.value, FactORM.key == change.key)
                        )
                    )
                    if any(row.forgotten for row in rows):
                        continue
                    current = next((row for row in rows if row.active), None)
                    if (
                        current is not None
                        and current.value != change.value
                        and local_time(current.observed_at) > observed
                    ):
                        continue
                    if current is None or current.value != change.value:
                        if current is not None:
                            current.active = False
                        current = FactORM(
                            category=change.category.value,
                            key=change.key,
                            value=change.value,
                            active=True,
                            forgotten=False,
                            source_refs=json.dumps(change.source_refs),
                            weight=0.0 if new_evidence else 1.0,
                            weight_at=now.isoformat(),
                            observed_at=observed.isoformat(),
                            last_recalled_at=day_end.isoformat(),
                            created_at=now.isoformat(),
                        )
                        db.add(current)
                        await db.flush()
                    else:
                        current.source_refs = json.dumps(
                            sorted(set(json.loads(current.source_refs)) | set(change.source_refs))
                        )
                        current.observed_at = max(local_time(current.observed_at), observed).isoformat()
                    for fact_id in change.supersedes:
                        retired = await db.get(FactORM, fact_id)
                        if (
                            retired is not None
                            and retired.id != current.id
                            and local_time(retired.observed_at) <= observed
                        ):
                            retired.active = False
                    if new_evidence:
                        recalled.add(current.id)
                for fact_id in recalled:
                    fact = await db.get(FactORM, fact_id)
                    if fact is None or not fact.active:
                        continue
                    seen = await db.scalar(
                        select(FactRecallORM).where(
                            FactRecallORM.fact_id == fact_id, FactRecallORM.day == day.isoformat()
                        )
                    )
                    if seen is not None:
                        continue
                    stamp = max(now, local_time(fact.weight_at), day_end)
                    fact.weight = fact_from_row(fact).score(stamp) + 2 ** (
                        -max(0, (stamp - day_end).total_seconds()) / (86400 * 90)
                    )
                    fact.weight_at = stamp.isoformat()
                    fact.last_recalled_at = max(day_end, local_time(fact.last_recalled_at)).isoformat()
                    db.add(FactRecallORM(fact_id=fact_id, day=day.isoformat()))
                delta = result.dissonance_delta
                if result.relief == "action_without_feedback":
                    delta = max(-0.05, delta)
                snapshot.state.dissonance = max(0.0, min(1.0, snapshot.state.dissonance + delta))
                if result.state_update is not None:
                    observed = max(evidence_dates.values())
                    self._apply_state(snapshot.state, result.state_update, observed, cutoff=observed)
                snapshot.last_dream_at = now
                snapshot.legacy_consolidated = True
                await self._save_snapshot(db, snapshot)
                await db.flush()
                facts = {
                    row.id: fact_from_row(row)
                    for row in await db.scalars(select(FactORM).where(FactORM.active.is_(True)))
                }
            self.snapshot, self.facts = snapshot, facts
            return True

    async def search(self, query: MemoryQuery, *, limit: int = 30) -> list[RecallHit]:
        """按词和日期读取有限候选，供语义筛选和降级回查。"""
        terms = [term.strip().casefold() for term in query.terms if term.strip()]
        hits: list[RecallHit] = []
        async with get_session() as db:
            for model, content_column, date_column in (
                (ExperienceORM, ExperienceORM.content, ExperienceORM.occurred_at),
                (DiaryORM, DiaryORM.content, DiaryORM.day),
                (FactORM, FactORM.value, FactORM.created_at),
            ):
                statement = select(model)
                if terms:
                    statement = statement.where(
                        or_(*(func.lower(content_column).contains(term, autoescape=True) for term in terms))
                    )
                if query.start:
                    statement = statement.where(date_column >= query.start.isoformat())
                if query.end:
                    statement = statement.where(date_column < (query.end + timedelta(days=1)).isoformat())
                if model is FactORM:
                    statement = statement.where(FactORM.active.is_(True))
                rows = list(await db.scalars(statement.order_by(date_column.desc()).limit(limit)))
                if model is DiaryORM:
                    rows = list(_best_diary_per_day(rows).values())
                for row in rows:
                    if isinstance(row, ExperienceORM):
                        hit = RecallHit(
                            ref=f"experience:{row.id}", content=public_text(row.content), occurred_at=row.occurred_at
                        )
                    elif isinstance(row, DiaryORM):
                        hit = RecallHit(
                            ref=f"diary:{row.id}",
                            content=("[Legacy session summary] " if row.source.startswith("legacy") else "")
                            + public_text(row.content),
                            occurred_at=row.day,
                            source_refs=json.loads(row.source_refs),
                        )
                    else:
                        hit = RecallHit(
                            ref=f"fact:{row.id}",
                            content=f"{row.category}/{row.key}: {public_text(row.value)}",
                            occurred_at=row.created_at,
                            source_refs=json.loads(row.source_refs),
                        )
                    if len(hit.content) > 2400:
                        position = min(
                            (hit.content.casefold().find(term) for term in terms if term in hit.content.casefold()),
                            default=0,
                        )
                        start = max(0, position - 300)
                        hit.content = (
                            ("…" if start else "")
                            + hit.content[start : start + 2400]
                            + "… [Read source for full context]"
                        )
                    hits.append(hit)
        hits.sort(
            key=lambda item: (sum(term in item.content.casefold() for term in terms), item.occurred_at), reverse=True
        )
        return hits[:limit]

    async def read_source(self, ref: str, *, offset: int = 0, limit: int = 6000) -> str:
        """分页读取来源及相邻素材，不暴露私有思考。"""
        if offset < 0 or not 1 <= limit <= 12000:
            raise ValueError("Use offset >= 0 and limit 1..12000")
        context_ref = re.fullmatch(r"context:([0-9a-f]{64})", ref)
        task_ref = re.fullmatch(r"task_output:([0-9a-f]{32}):([0-9a-f]{32})", ref)
        if context_ref or task_ref:
            if context_ref:
                path = mas_config.data_dir.resolve() / "context_sources" / (context_ref[1] + ".txt")
                content = public_text(path.read_text(encoding="utf-8"))
            else:
                assert task_ref is not None
                path = mas_config.data_dir.resolve() / "agent_tasks" / task_ref[1] / (task_ref[2] + ".json")
                result = ToolResult.model_validate_json(path.read_text(encoding="utf-8"))
                content = (
                    public_text(result.text)
                    + "\nResources: "
                    + json.dumps([item.model_dump() for item in result.resources])
                )
            return self._page(ref, content, offset, limit)
        match = re.fullmatch(r"(experience|diary|fact):(\d+)", ref)
        if match is None or offset < 0 or not 1 <= limit <= 12000:
            raise ValueError("Use experience:N, diary:N or fact:N, offset >= 0 and limit 1..12000")
        kind, raw_id = match.groups()
        async with get_session() as db:
            if kind == "experience":
                row = await db.get(ExperienceORM, int(raw_id))
                if row is None:
                    raise ValueError("Experience not found")
                previous = list(
                    await db.scalars(
                        select(ExperienceORM)
                        .where(ExperienceORM.session_id == row.session_id, ExperienceORM.id < row.id)
                        .order_by(ExperienceORM.id.desc())
                        .limit(2)
                    )
                )
                following = list(
                    await db.scalars(
                        select(ExperienceORM)
                        .where(ExperienceORM.session_id == row.session_id, ExperienceORM.id > row.id)
                        .order_by(ExperienceORM.id)
                        .limit(2)
                    )
                )
                content = "\n".join(
                    public_text(experience_from_row(item).describe()) for item in [*reversed(previous), row, *following]
                )
                content += "\nResources: " + row.resources
                if row.source:
                    content += "\nOrigin: " + row.source
            elif kind == "diary":
                diary = await db.get(DiaryORM, int(raw_id))
                if diary is None:
                    raise ValueError("Diary not found")
                content = f"[{diary.day} | {diary.source}] {public_text(diary.content)}\nSources: {diary.source_refs}"
            else:
                fact = await db.get(FactORM, int(raw_id))
                if fact is None or fact.forgotten:
                    raise ValueError("Fact is missing or forgotten")
                content = "[Superseded or invalid fact] " if not fact.active else ""
                content += public_text(fact_from_row(fact).describe()) + "\nSources: " + fact.source_refs
        return self._page(ref, content, offset, limit)

    @staticmethod
    def _page(ref: str, content: str, offset: int, limit: int) -> str:
        page = content[offset : offset + limit]
        if offset + limit < len(content):
            page += f"\n[Continue {ref} at offset {offset + limit}]"
        return page

    async def prepare_context(
        self,
        model: "CompactionModel",
        request: ModelRequest,
        messages: Sequence[ModelMessage],
        *,
        force: bool = False,
    ) -> tuple[ModelRequest, list[ModelMessage]]:
        """按模型预算整理工作历史，保存摘要与覆盖范围后才替换内存视图。

        先注入已有摘要；输入越过压缩线（force 时从 80% 降为压缩目标水位）时，
        按完整用户回合划分新旧历史，将旧摘要与旧回合一起压缩，目标是让整个
        请求回落到预算的 60%。预算不足或摘要不可用时发出警告并保留历史，
        SQLite 原文始终保留。

        :param model: 目标模型，提供预算配置与压缩器。
        :param request: 含当前输入、人格提示、检索内容及近期历史的请求。
        :param messages: 在途工具协议消息；对话压缩不触碰，原样返回。
        :param force: 将尝试压缩的触发线降为压缩目标水位。
        :return: 注入工作摘要并保留近期历史的请求，与未改动的在途消息。
        :raises RuntimeError: 摘要期间切换了会话，不能提交旧会话的覆盖范围。
        """
        async with self._context_lock:
            session_id = self.session.session_id
            base_system = request.system or ""
            if self.snapshot.working_summary:
                request = replace(
                    request,
                    system=base_system
                    + "\n[Working context summary]\n"
                    + _visible_working_summary(self.snapshot.working_summary),
                )
            budget = input_budget(model.config)
            tokens = request_tokens(request)
            if not over_budget(tokens, budget, force=force):
                logger.debug(f"[Context] within budget | input={tokens} budget={budget}")
                return request, list(messages)
            history = list(request.history)
            # 保留完整的最近用户回合，不在 assistant 中间划分摘要范围。
            boundaries = [i for i, turn in enumerate(history) if turn.role == "user" and i > 0]
            boundary = next((i for i in reversed(boundaries) if len(history) - i >= 4), 0)
            if not boundary and boundaries:
                boundary = boundaries[-1]
            for candidate in boundaries:
                if candidate < boundary:
                    continue
                retained = replace(request, system=base_system, history=history[candidate:])
                if request_tokens(retained) + 192 < budget * COMPACT_TARGET:
                    boundary = candidate
                    break
            old, recent = history[:boundary], history[boundary:]
            if not old and not self.snapshot.working_summary:
                if request_tokens(request) > budget:
                    warnings.warn(
                        "The current input and persona exceed context_window", ContextOverflowWarning, stacklevel=2
                    )
                return request, list(messages)
            base = replace(request, system=base_system, history=recent)
            allowance = int(budget * COMPACT_TARGET) - request_tokens(base) - 64
            if allowance < 128:
                warnings.warn(
                    "The current input leaves no room for a useful history summary; keeping history",
                    ContextOverflowWarning,
                    stacklevel=2,
                )
                return request, list(messages)
            transcript = (
                self.snapshot.working_summary
                + "\n"
                + "\n".join(
                    f"[experience:{turn.id} | {turn.timestamp.isoformat()} | {turn.role}] {turn.content}"
                    for turn in old
                )
            )
            if model.compactor is None:
                logger.debug(f"[Context] kept | compactor unavailable | input={tokens} budget={budget}")
                return request, list(messages)
            summary = await model.compactor.summarize(transcript, min(4096, allowance), available_tokens=allowance)
            if summary is None:
                logger.debug(f"[Context] kept | summary unavailable | input={tokens} budget={budget}")
                return request, list(messages)
            through = old[-1].id if old else self.snapshot.summary_through
            async with self._lock:
                if session_id != self.session.session_id:
                    raise RuntimeError("The session changed during context compression")
                snapshot = self.snapshot.model_copy(deep=True)
                snapshot.working_summary, snapshot.summary_through = summary, through
                async with get_session() as db:
                    await self._save_snapshot(db, snapshot)
                self.snapshot = snapshot
                self.recent_turns = deque(turn for turn in self.recent_turns if turn.id > through)
            visible_summary = _visible_working_summary(summary)
            compressed = replace(base, system=base_system + "\n[Working context summary]\n" + visible_summary)
            logger.info(
                f"[Context] compressed | turns {len(old)} -> summary {estimate_tokens(visible_summary)}tok "
                f"(stored {estimate_tokens(summary)}tok) coverage=experience:{through} | "
                f"input {tokens} -> {request_tokens(compressed)}/{budget}"
            )
            return compressed, list(messages)
