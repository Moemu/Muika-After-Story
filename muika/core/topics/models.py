"""主动话题的类型与候选数据。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class TopicKind(str, Enum):
    """主动话题的用途类型，决定触发、去重与预算。"""

    GREETING = "greeting"
    """时段问候（早/午/晚）。"""
    OCCASION = "occasion"
    """节日/纪念日等日历事件。"""
    REFLECTION = "reflection"
    """情绪/关系驱动的主动开口（无素材）。"""
    MATERIAL = "material"
    """外部素材（RSS/静态库）的短表达。"""
    DAILY = "daily"
    """静态话题库的日常闲谈。"""


class TopicSource(Enum):
    STATIC = "static"
    """内部预设哲学/彩蛋/关系话题"""
    EVENT = "event"
    """外部输入的动态事件话题（如 RSS 摘要）"""


@dataclass
class BaseTopic:
    id: str
    source: TopicSource
    category: str
    content: str = ""
    tags: list[str] = field(default_factory=list)
    cooldown_days: int = 7
    kind: TopicKind = TopicKind.DAILY
    dedupe_key: str = ""

    def __post_init__(self) -> None:
        if not self.dedupe_key:
            self.dedupe_key = self.id


@dataclass
class StaticTopic(BaseTopic):
    source = TopicSource.STATIC


@dataclass
class EventTopic(BaseTopic):
    source = TopicSource.EVENT
    title: str = ""
    content: str = ""
    date: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M"))
    kind: TopicKind = TopicKind.MATERIAL
