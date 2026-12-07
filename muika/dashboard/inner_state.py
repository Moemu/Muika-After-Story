"""公开的心绪、话题和意图视图。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel

from .contract import Context, Empty, Operations, Result, declare_operation, timestamp

if TYPE_CHECKING:
    from .core import CoreDashboard

routes = Operations()


class RhythmView(BaseModel):
    mood: Literal["calm", "bored", "lonely"]
    attention: float
    loneliness: float
    curiosity: float
    boredom: float
    lastInteraction: str
    lastProactiveAt: str | None


class TopicView(BaseModel):
    id: str
    seed: str
    type: str
    startedAt: str
    userEngaged: bool


class StateNode(BaseModel):
    name: str
    peers: list[str]
    active: bool
    connected: bool
    syncError: str | None


class IntentionView(BaseModel):
    id: str
    description: str
    status: Literal["open", "acting", "awaiting_feedback", "resolved", "abandoned"]
    updatedAt: str
    sourceRefs: list[str]
    taskId: str | None


class InnerStateView(BaseModel):
    mood: str
    reason: str
    moodUpdatedAt: str | None
    dissonance: float
    lastConsideredAt: str | None
    rhythm: RhythmView
    topic: TopicView | None
    node: StateNode | None
    intentions: list[IntentionView]


def read_inner_state(core: CoreDashboard) -> InnerStateView:
    state, persistent = core.core.state, core.core.memory.persistent
    topic, node = state.active_topic, core.link()
    return InnerStateView.model_validate(
        {
            "mood": persistent.mood,
            "reason": persistent.reason,
            "dissonance": persistent.dissonance,
            "moodUpdatedAt": timestamp(persistent.mood_updated_at) if persistent.mood_updated_at else None,
            "lastConsideredAt": timestamp(persistent.last_considered_at) if persistent.last_considered_at else None,
            "rhythm": {
                "mood": state.mood,
                "attention": state.attention,
                "loneliness": state.loneliness,
                "curiosity": state.curiosity,
                "boredom": state.boredom,
                "lastInteraction": timestamp(state.last_interaction),
                "lastProactiveAt": timestamp(state.last_proactive_at) if state.last_proactive_at else None,
            },
            "topic": (
                {
                    "id": topic.topic_id,
                    "seed": topic.topic_seed,
                    "type": topic.topic_type,
                    "startedAt": timestamp(topic.started_at),
                    "userEngaged": topic.user_engaged,
                }
                if topic
                else None
            ),
            "node": (
                {
                    "name": node.name,
                    "peers": node.nodes,
                    "active": node.active,
                    "connected": node.connected,
                    "syncError": node.sync_error,
                }
                if node
                else None
            ),
            "intentions": [
                {
                    "id": item.id,
                    "description": item.description,
                    "status": item.status,
                    "updatedAt": timestamp(item.updated_at),
                    "sourceRefs": item.source_refs,
                    "taskId": item.task_id,
                }
                for item in persistent.intentions
            ],
        }
    )


@declare_operation(routes, "inner_state.get", "GET", "/inner-state", Empty, Empty, InnerStateView)
async def inner_state_get(ctx: Context, _params: Empty, _body: Empty) -> Result[InnerStateView]:
    return Result(read_inner_state(ctx.require_core()))
