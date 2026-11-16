"""主动话题的冷却、频率与互动预算。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from muika.database.crud import TopicHistoryCRUD
from muika.database.db import get_session
from muika.utils.logger import logger

from .models import TopicKind


@dataclass(frozen=True)
class KindBudget:
    """某类主动话题的每日上限与最小间隔。

    ``base_daily`` 是低互动时的默认上限，不是"每日至少 N 条"；
    ``max_daily`` 是高互动时的上限；已由 PROACTIVE_COOLDOWN 负责间隔的类别可把
    ``min_gap_minutes`` 留 0。
    """

    base_daily: int
    max_daily: int
    min_gap_minutes: int
    cooldown_days: float = 0.0


KIND_BUDGETS: dict[TopicKind, KindBudget] = {
    TopicKind.GREETING: KindBudget(base_daily=2, max_daily=3, min_gap_minutes=120),
    TopicKind.OCCASION: KindBudget(base_daily=1, max_daily=1, min_gap_minutes=0),
    TopicKind.REFLECTION: KindBudget(base_daily=1, max_daily=2, min_gap_minutes=0),
    TopicKind.MATERIAL: KindBudget(base_daily=1, max_daily=2, min_gap_minutes=180, cooldown_days=3),
    TopicKind.DAILY: KindBudget(base_daily=1, max_daily=2, min_gap_minutes=120),
}

GLOBAL_MIN_GAP_MINUTES: int = 45
"""任意两条主动消息之间的防刷屏间隔（跨类型）；数值待维护者批准。"""
GLOBAL_DAILY_LIMIT: int = 8
"""24 小时内主动消息总上限（跨类型，防止各类上限叠加刷屏）；数值待批准。"""

_KIND_TOPIC_PREFIX: dict[TopicKind, str] = {
    TopicKind.OCCASION: "occasion:",
    TopicKind.GREETING: "greeting:",
    TopicKind.REFLECTION: "reflection:",
    TopicKind.MATERIAL: "event_rss_",
}


async def topic_available(dedupe_key: str, kind: TopicKind, now: datetime) -> bool:
    """判断某个去重键是否还能使用（节日/问候当天一次；素材按冷却天数）。"""
    try:
        async with get_session() as db_session:
            record = await TopicHistoryCRUD.get_by_topic_id(db_session, dedupe_key)
    except Exception as e:  # noqa: BLE001
        # DB 出错时按可用处理（fail-open）：节日/问候重复风险低，避免查询故障让主动永久失效。
        logger.error(f"[TopicManager] Availability check failed for {dedupe_key!r}: {e}")
        return True
    if record is None:
        return True
    if kind in (TopicKind.OCCASION, TopicKind.GREETING):
        return False
    budget = KIND_BUDGETS[kind]
    return (now - datetime.fromisoformat(record.last_used_at)) >= timedelta(days=budget.cooldown_days)


async def _interaction_ratio(now: datetime) -> float:
    """近 7 天已使用话题的回应比例，用于选择各类每日上限。"""
    try:
        async with get_session() as db_session:
            records = await TopicHistoryCRUD.list_recent(db_session, since=(now - timedelta(days=7)).isoformat())
    except Exception as e:  # noqa: BLE001
        logger.error(f"[TopicManager] Interaction ratio query failed: {e}")
        return 0.0
    uses = sum(record.use_count for record in records)
    engaged = sum(record.engaged_count for record in records)
    return engaged / uses if uses else 0.0


def _kind_matches(topic_id: str, kind: TopicKind) -> bool:
    """按 topic_id 前缀判断记录是否属于某类主动话题。"""
    prefix = _KIND_TOPIC_PREFIX.get(kind)
    if prefix is not None:
        return topic_id.startswith(prefix)
    if kind is TopicKind.DAILY:
        return not any(topic_id.startswith(item) for item in _KIND_TOPIC_PREFIX.values())
    return True


async def kind_budget_block(kind: TopicKind, now: datetime) -> Optional[str]:
    """返回该类主动话题被预算拦截的原因；None 表示允许。"""
    try:
        async with get_session() as db_session:
            records = await TopicHistoryCRUD.list_recent(db_session, since=(now - timedelta(days=1)).isoformat())
    except Exception as e:  # noqa: BLE001
        logger.error(f"[TopicManager] Budget query failed for {kind.value}: {e}")
        return None
    if records:
        latest = max(datetime.fromisoformat(record.last_used_at) for record in records)
        if (now - latest).total_seconds() < GLOBAL_MIN_GAP_MINUTES * 60:
            return "global_gap"
    if len(records) >= GLOBAL_DAILY_LIMIT:
        return "global_budget"
    budget = KIND_BUDGETS[kind]
    ratio = await _interaction_ratio(now)
    daily_limit = budget.max_daily if ratio >= 0.5 else budget.base_daily
    recent = [record for record in records if _kind_matches(record.topic_id, kind)]
    if len(recent) >= daily_limit:
        return "daily_budget"
    if budget.min_gap_minutes > 0 and recent:
        latest = max(datetime.fromisoformat(record.last_used_at) for record in recent)
        if (now - latest).total_seconds() < budget.min_gap_minutes * 60:
            return "min_gap"
    return None
