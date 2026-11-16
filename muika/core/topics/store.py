"""静态话题库的加载与索引。"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import yaml

from muika.utils.logger import logger

from .models import StaticTopic, TopicSource

TOPICS_PATH = Path("configs/topics.yml")
"""用户话题库路径。"""
BUILTIN_TOPICS_PATH = Path(__file__).resolve().parents[2] / "topics" / "topics.yml"
"""包内默认话题库路径。"""


class TopicStore:
    """从 YAML 文件加载并索引静态话题种子"""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path
        self._by_category: dict[str, list[StaticTopic]] = {}
        self.reload()

    def _current_path(self) -> Path:
        """返回当前生效的用户或包内话题库路径。"""
        if self._path is not None:
            return self._path
        return TOPICS_PATH if TOPICS_PATH.is_file() else BUILTIN_TOPICS_PATH

    def _load_from(self, path: Path) -> dict[str, list[StaticTopic]]:
        new_map: dict[str, list[StaticTopic]] = {}
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        if not isinstance(data, dict):
            raise ValueError("topics.yml must be a mapping containing a 'topics' list")
        for entry in data.get("topics", []):
            concept = entry.get("concept", entry.get("content", ""))
            topic = StaticTopic(
                id=entry["id"],
                source=TopicSource.STATIC,
                category=entry.get("category", entry.get("type", "misc")),
                content=concept,
                tags=entry.get("tags", []),
                cooldown_days=entry.get("cooldown_days", 7),
            )
            new_map.setdefault(topic.category, []).append(topic)
        return new_map

    def reload(self) -> None:
        """重新解析话题文件并原子替换索引；解析失败时保留旧话题。"""
        path = self._current_path()
        try:
            new_map = self._load_from(path)
        except FileNotFoundError:
            logger.warning(f"[TopicStore] topics.yml not found at {path} — static topics disabled")
            return
        except Exception as e:
            logger.error(f"[TopicStore] Failed to (re)load topics.yml, keeping previous topics: {e}")
            return

        self._by_category = new_map
        total = sum(len(v) for v in new_map.values())
        logger.debug(f"[TopicStore] Loaded {total} static topics across {len(new_map)} categories")

    def get_by_category(self, category: str) -> list[StaticTopic]:
        return self._by_category.get(category, [])

    def categories(self) -> list[str]:
        return list(self._by_category.keys())

    def is_empty(self) -> bool:
        return not self._by_category
