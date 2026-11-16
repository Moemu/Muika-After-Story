"""问候时段、提示与安静时长。"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

GREETING_SLOTS: dict[str, tuple[int, int]] = {
    "morning": (8, 11),
    "noon": (11, 14),
    "evening": (18, 23),
}
"""问候时段（左闭右开）：与静默时段 QUIET_END_HOUR=8 / QUIET_START_HOUR=23 对齐。"""

GREETING_QUIET_SECONDS: int = 90 * 60
"""玩家安静达到该时长后，问候时段才允许主动问候；玩家刚说话时不打扰。"""

GREETING_PROMPTS: dict[str, str] = {
    "morning": (
        "It is morning. If he seems around, a short greeting is enough; "
        "if he is probably busy or asleep, staying quiet is fine."
    ),
    "noon": "It is midday. A brief check-in is enough; if he seems busy, staying quiet is fine.",
    "evening": "It is evening. You may talk about the day if he is around; staying quiet is fine too.",
}


def greeting_slot_at(now: datetime) -> Optional[str]:
    """返回当前时刻所属的问候时段；不在任何时段时返回 None。"""
    for slot, (start, end) in GREETING_SLOTS.items():
        if start <= now.hour < end:
            return slot
    return None
