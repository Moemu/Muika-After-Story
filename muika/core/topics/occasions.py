"""内置节日、用户规则与触发日期。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Optional

import yaml

from muika.utils.logger import logger
from muika.utils.lunar import festival_dates, lunar_to_solar

OCCASIONS_PATH = Path("configs/occasions.yml")
"""用户可编辑的节日规则覆盖路径。"""
BUILTIN_OCCASIONS_PATH = Path(__file__).resolve().parents[2] / "topics" / "occasions.yml"
"""包内默认节日规则路径。"""


@dataclass(frozen=True)
class OccasionRule:
    """一条节日事件规则；日期来自内置节日表或用户自定义的公历/农历。"""

    id: str
    name: str
    prompt: str = ""
    window_days: int = 1
    enabled: bool = True
    date: Optional[tuple[int, int]] = None
    lunar: Optional[tuple[int, int]] = None


def _load_yaml_rules(path: Path) -> list[dict]:
    """读取节日规则 YAML（顶层 list，或包含 events 的 mapping）。"""
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if isinstance(data, dict):
        data = data.get("events", [])
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict) and item.get("id")]


def _rule_from_entry(entry: dict) -> OccasionRule:
    """把一条 YAML 规则转换为 OccasionRule。"""
    date_value = entry.get("date")
    lunar_value = entry.get("lunar")
    date_pair = tuple(date_value) if isinstance(date_value, (list, tuple)) and len(date_value) == 2 else None
    lunar_pair = tuple(lunar_value) if isinstance(lunar_value, (list, tuple)) and len(lunar_value) == 2 else None
    return OccasionRule(
        id=str(entry["id"]),
        name=str(entry.get("name", entry["id"])),
        prompt=str(entry.get("prompt", "")),
        window_days=int(entry.get("window_days", 1)),
        enabled=bool(entry.get("enabled", True)),
        date=date_pair,
        lunar=lunar_pair,
    )


def load_occasion_rules(user_path: Optional[Path] = None) -> list[OccasionRule]:
    """加载内置节日规则与用户覆盖；同 id 的用户规则覆盖内置规则。"""
    merged: dict[str, OccasionRule] = {}
    for entry in _load_yaml_rules(BUILTIN_OCCASIONS_PATH):
        rule = _rule_from_entry(entry)
        merged[rule.id] = rule
    path = user_path if user_path is not None else OCCASIONS_PATH
    if path.is_file():
        try:
            for entry in _load_yaml_rules(path):
                rule = _rule_from_entry(entry)
                merged[rule.id] = rule
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[Occasions] Failed to load {path}: {exc}")
    return list(merged.values())


def _occasion_day(rule: OccasionRule, today: date) -> Optional[date]:
    """返回规则在 *today* 附近的公历日期；无法确定时返回 None。"""
    if rule.date is not None:
        try:
            return date(today.year, rule.date[0], rule.date[1])
        except ValueError:
            return None
    if rule.lunar is not None:
        for lunar_year in (today.year, today.year - 1):
            try:
                candidate = lunar_to_solar(lunar_year, rule.lunar[0], rule.lunar[1])
            except ValueError:
                continue
            if abs((today - candidate).days) <= max(rule.window_days, 1):
                return candidate
        try:
            return lunar_to_solar(today.year, rule.lunar[0], rule.lunar[1])
        except ValueError:
            return None
    return festival_dates(today.year).get(rule.name)


def due_occasions(rules: list[OccasionRule], today: date) -> list[tuple[OccasionRule, date]]:
    """返回 *today* 触发窗口内的节日规则，按距离今天由近到远排序。"""
    due: list[tuple[OccasionRule, date]] = []
    for rule in rules:
        if not rule.enabled:
            continue
        day = _occasion_day(rule, today)
        if day is None:
            continue
        if abs((today - day).days) <= max(rule.window_days, 1) // 2:
            due.append((rule, day))
    due.sort(key=lambda item: abs((today - item[1]).days))
    return due
