"""按节日、问候、素材和静态话题选择候选并追踪互动。"""

from __future__ import annotations

import random
from collections import deque
from datetime import datetime, timedelta
from typing import Optional

from muika.config import mas_config
from muika.database.crud import TopicHistoryCRUD
from muika.database.db import get_session
from muika.utils.logger import logger

from ..state import MuikaState
from . import budget, greetings
from .models import BaseTopic, EventTopic, StaticTopic, TopicKind, TopicSource
from .occasions import due_occasions, load_occasion_rules
from .store import TopicStore

TOPIC_WEIGHTS: dict[str, float] = {
    "relationship": 0.35,
    "philosophy": 0.25,
    "trivia": 0.20,
    "story": 0.10,
    "meta": 0.05,
}

_RECENT_TYPE_PENALTY: float = 0.25
_RECENT_TYPE_WINDOW: int = 3


class TopicManager:
    """话题选择与历史追踪的调度器。"""

    def __init__(self) -> None:
        global _topic_manager
        self.store = TopicStore()
        self._recent_categories: deque[str] = deque(maxlen=_RECENT_TYPE_WINDOW)
        self._event_queue: deque[EventTopic] = deque()
        self._occasion_rules = load_occasion_rules()
        _topic_manager = self

    def reload_store(self) -> None:
        """重新加载话题种子库与节日规则（话题/配置被修改后调用）。"""
        self.store.reload()
        self._occasion_rules = load_occasion_rules()

    def enqueue_event(self, topic: EventTopic) -> None:
        """从外部（如 DigestAgent / 分身）注入动态新闻；同一话题不重复排队。"""
        if any(queued.id == topic.id for queued in self._event_queue):
            logger.debug(f"[TopicManager] Event topic already queued: {topic.id}")
            return
        self._event_queue.append(topic)

    async def _get_available_candidates(self) -> dict[str, list[tuple[StaticTopic, float]]]:
        """获取所有度过冷却期的话题，并根据历史互动率计算独立权重。"""
        candidates: dict[str, list[tuple[StaticTopic, float]]] = {}
        try:
            async with get_session() as db_session:
                now = datetime.now()

                for category in self.store.categories():
                    valid_topics: list[tuple[StaticTopic, float]] = []
                    for topic in self.store.get_by_category(category):
                        history_record = await TopicHistoryCRUD.get_by_topic_id(db_session, topic.id)

                        if not history_record:
                            valid_topics.append((topic, 1.0))
                            continue

                        last_used_time = datetime.fromisoformat(history_record.last_used_at)
                        if (now - last_used_time) < timedelta(days=topic.cooldown_days):
                            continue

                        topic_weight = 1.0
                        if history_record.use_count >= 2:
                            engagement_rate = history_record.engaged_count / history_record.use_count
                            if engagement_rate < 0.3:
                                topic_weight = 0.3
                            elif engagement_rate < 0.5:
                                topic_weight = 0.6

                        valid_topics.append((topic, topic_weight))

                    if valid_topics:
                        candidates[category] = valid_topics
                return candidates
        except Exception as e:
            logger.error(f"[TopicManager] DB cooldown check failed: {e}")
            return {
                category: [(topic, 1.0) for topic in self.store.get_by_category(category)]
                for category in self.store.categories()
                if self.store.get_by_category(category)
            }

    async def get_next_topic(self, state: MuikaState, now: Optional[datetime] = None) -> Optional[BaseTopic]:
        """按 occasion → greeting → material → daily 的触发链选择下一个主动话题。"""
        if state.active_topic is not None:
            return None
        moment = now or datetime.now()
        player_moment = mas_config.to_player_time(moment)
        today = player_moment.date()

        for rule, day in due_occasions(self._occasion_rules, today):
            dedupe_key = f"occasion:{rule.id}:{day.isoformat()}"
            if await self._topic_available(dedupe_key, TopicKind.OCCASION, moment):
                logger.debug(f"[TopicManager] Occasion due: {rule.id} ({day.isoformat()})")
                return BaseTopic(
                    id=dedupe_key,
                    source=TopicSource.STATIC,
                    category="occasion",
                    content=rule.prompt or f"It is {rule.name} today.",
                    kind=TopicKind.OCCASION,
                    dedupe_key=dedupe_key,
                )

        greeting = self._greeting_topic(player_moment)
        if greeting is not None and await self._topic_available(greeting.dedupe_key, TopicKind.GREETING, moment):
            return greeting

        # 优先级：外部动态事件（material，出队前复查冷却）
        while self._event_queue:
            topic = self._event_queue.popleft()
            if await self._topic_available(topic.dedupe_key or topic.id, TopicKind.MATERIAL, moment):
                logger.debug(f"[TopicManager] Popped event topic: {topic.id}")
                return topic
            logger.debug(f"[TopicManager] Skipped used event topic: {topic.id}")

        # 优先级 2 & 3：根据权重和冷却机制从静态话题中选择
        if self.store.is_empty():
            return None

        weights = dict(TOPIC_WEIGHTS)
        if state.boredom > state.curiosity:
            weights["trivia"] = weights.get("trivia", 0.0) + 0.10
            weights["story"] = weights.get("story", 0.0) + 0.05
            weights["philosophy"] = max(0.0, weights.get("philosophy", 0.0) - 0.10)
            weights["meta"] = max(0.0, weights.get("meta", 0.0) - 0.05)

        candidates_by_cat = await self._get_available_candidates()

        if not candidates_by_cat:
            logger.debug("[TopicManager] All static topics in cooldown.")
            return None

        filtered_weights = {t: weights.get(t, 0.05) for t in candidates_by_cat}
        for recent_cat in self._recent_categories:
            if recent_cat in filtered_weights:
                filtered_weights[recent_cat] *= _RECENT_TYPE_PENALTY
        total = sum(filtered_weights.values())
        if total == 0:
            return None
        for k in filtered_weights:
            filtered_weights[k] /= total

        chosen_cat = random.choices(
            list(filtered_weights.keys()),
            weights=list(filtered_weights.values()),
            k=1,
        )[0]

        # 在选定类型内按 individual_weight 加权选择
        cat_candidates = candidates_by_cat[chosen_cat]
        chosen = random.choices(
            [c[0] for c in cat_candidates],
            weights=[c[1] for c in cat_candidates],
            k=1,
        )[0]
        self._recent_categories.append(chosen_cat)
        logger.debug(
            f"[TopicManager] Selected topic: {chosen.id!r} (category={chosen.category}) "
            f"recent_categories={list(self._recent_categories)}"
        )
        return chosen

    def _greeting_topic(self, now: datetime) -> Optional[BaseTopic]:
        """返回当前时段可用的问候话题；不在任何问候时段时返回 None。"""
        slot = greetings.greeting_slot_at(now)
        if slot is None:
            return None
        dedupe_key = f"greeting:{slot}:{now:%Y-%m-%d}"
        return BaseTopic(
            id=dedupe_key,
            source=TopicSource.STATIC,
            category="greeting",
            content=greetings.GREETING_PROMPTS[slot],
            kind=TopicKind.GREETING,
            dedupe_key=dedupe_key,
        )

    async def _topic_available(self, dedupe_key: str, kind: TopicKind, now: datetime) -> bool:
        """检查候选的去重键和冷却期。"""
        return await budget.topic_available(dedupe_key, kind, now)

    async def kind_budget_block(self, kind: TopicKind, now: datetime) -> Optional[str]:
        """返回该类主动话题被预算拦截的原因；None 表示允许。"""
        return await budget.kind_budget_block(kind, now)

    async def mark_engaged(self, topic_id: str) -> None:
        """标记一次会话内的主动话题被玩家回应（只更新互动计数）。"""
        try:
            async with get_session() as db_session:
                await TopicHistoryCRUD.mark_engaged(db_session, topic_id)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[TopicManager] Failed to mark engagement for {topic_id!r}: {e}")

    async def record_topic_used(self, topic_id: str, *, user_engaged: bool) -> None:
        """将话题使用记录写入 TopicHistory，供后续冷却期检查。"""
        try:
            async with get_session() as db_session:
                await TopicHistoryCRUD.record(db_session, topic_id=topic_id, user_engaged=user_engaged)
            logger.debug(f"[TopicManager] Recorded topic {topic_id!r} (engaged={user_engaged})")
        except Exception as e:
            logger.error(f"[TopicManager] Failed to record topic history for {topic_id!r}: {e}")

    async def get_engagement_stats(self, top_n: int = 10) -> str:
        """返回 Top-N 话题的互动统计文本，供自省使用。

        格式：每行 ``- topic_id (category): used Nx, engaged Mx (P%)``
        空/异常时返回占位文本。
        """
        try:
            async with get_session() as db_session:
                records = await TopicHistoryCRUD.list_all(db_session, limit=top_n)
        except Exception as e:
            logger.error(f"[TopicManager] get_engagement_stats failed: {e}")
            return "(no topic history available)"

        if not records:
            return "(no topic history available)"

        topic_to_category: dict[str, str] = {}
        for category in self.store.categories():
            for topic in self.store.get_by_category(category):
                topic_to_category[topic.id] = category

        lines: list[str] = []
        for r in records:
            category = topic_to_category.get(r.topic_id, "unknown")
            rate = (r.engaged_count / r.use_count * 100) if r.use_count > 0 else 0.0
            lines.append(f"- {r.topic_id} ({category}): used {r.use_count}x, engaged {r.engaged_count}x ({rate:.0f}%)")
        return "\n".join(lines)


_topic_manager: Optional[TopicManager] = None
"""运行时唯一的 TopicManager（由 Muika 构造时写入）。"""


def get_topic_manager() -> Optional[TopicManager]:
    """获取运行时 TopicManager 实例（未构造时返回 None）。"""
    return _topic_manager
