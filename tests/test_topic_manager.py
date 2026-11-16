"""``TopicStore``（临时 YAML 注入）与 ``TopicManager.get_next_topic`` 测试。"""

import asyncio
import random
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select

from muika.config import mas_config
from muika.core.actions.tools import _topics as topic_tools
from muika.core.state import ActiveTopicState, MuikaState
from muika.core.topics import EventTopic, TopicManager, TopicSource, TopicStore
from muika.core.topics import editing as topic_editing
from muika.core.topics import manager as topic_manager_module
from muika.core.topics import store as topic_store_module
from muika.database import db as database_module
from muika.database.crud import TopicHistoryCRUD
from muika.database.orm_models import SelfModificationORM
from muika.llm.utils.tools import ToolError


def _write_topics(tmp_path: Path, topics: list[dict]) -> Path:
    p = tmp_path / "topics.yml"
    p.write_text(yaml.safe_dump({"topics": topics}), encoding="utf-8")
    return p


@pytest.fixture(autouse=True)
def _disable_greeting_slots(monkeypatch):
    """话题选择测试只验证静态/事件候选，不受时段问候干扰。"""
    monkeypatch.setattr("muika.core.topics.greetings.GREETING_SLOTS", {})


def _manager_with_store(store: TopicStore) -> TopicManager:
    """用 ``__new__`` 构造 TopicManager，手动注入 store 与内部队列。"""
    tm = TopicManager.__new__(TopicManager)
    tm.store = store
    tm._recent_categories = deque(maxlen=3)
    tm._event_queue = deque()
    tm._occasion_rules = []
    return tm


# ---------------------------------------------------------------------------
# TopicStore
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("entry", "categories", "category", "content"),
    [
        ({"id": "a1", "category": "trivia", "concept": "moon"}, ["trivia"], "trivia", "moon"),
        ({"id": "a1", "concept": "moon"}, ["misc"], "misc", "moon"),
        ({"id": "a1", "content": "star"}, ["misc"], "misc", "star"),
    ],
    ids=["indexed", "concept_field", "content_fallback"],
)
def test_topic_store_loads_and_indexes(tmp_path, entry, categories, category, content):
    store = TopicStore(_write_topics(tmp_path, [entry]))
    assert store.categories() == categories
    assert [t.id for t in store.get_by_category(category)] == ["a1"]
    assert store.get_by_category(category)[0].content == content
    assert store.is_empty() is False


def test_topic_store_missing_file_empty(tmp_path):
    store = TopicStore(tmp_path / "nope.yml")
    assert store.is_empty() is True


def test_topic_store_invalid_yaml_empty(tmp_path):
    p = tmp_path / "topics.yml"
    p.write_text("not: [valid", encoding="utf-8")
    store = TopicStore(p)
    assert store.is_empty() is True


def test_topic_store_prefers_user_override_and_falls_back_to_builtin(tmp_path, monkeypatch):
    user_path = tmp_path / "configs/topics.yml"
    builtin_path = _write_topics(tmp_path, [{"id": "builtin", "concept": "default"}])
    monkeypatch.setattr(topic_store_module, "TOPICS_PATH", user_path)
    monkeypatch.setattr(topic_store_module, "BUILTIN_TOPICS_PATH", builtin_path)
    store = TopicStore()
    assert store.get_by_category("misc")[0].id == "builtin"

    user_path.parent.mkdir()
    user_path.write_text(yaml.safe_dump({"topics": [{"id": "user", "concept": "custom"}]}), encoding="utf-8")
    store.reload()

    assert store.get_by_category("misc")[0].id == "user"


@pytest.mark.asyncio
async def test_topic_mutations_hold_lock_until_write(tmp_path, monkeypatch):
    topic_path = tmp_path / "topics.yml"
    topic_path.write_text(
        "topics:\n  - id: first\n    category: trivia\n    concept: old\n    cooldown_days: 7\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(topic_store_module, "TOPICS_PATH", topic_path)
    monkeypatch.setattr(topic_store_module, "BUILTIN_TOPICS_PATH", topic_path)
    monkeypatch.setattr(topic_editing, "_TOPICS_LOCK", asyncio.Lock())
    monkeypatch.setattr(mas_config, "action_permission", "self_modify")
    active = 0
    max_active = 0

    async def delayed_write(new_text: str, reason: str, action: str) -> str:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        topic_path.write_text(new_text, encoding="utf-8")
        active -= 1
        return reason + action

    monkeypatch.setattr(topic_editing, "_apply_topics_change", delayed_write)

    await asyncio.gather(
        topic_tools.topic_update("first", concept="new", reason="update"),
        topic_tools.topic_add("second", "trivia", "second", reason="add"),
    )

    data = yaml.safe_load(topic_path.read_text(encoding="utf-8"))
    assert max_active == 1
    assert {item["id"] for item in data["topics"]} == {"first", "second"}
    assert data["topics"][0]["concept"] == "new"


async def test_topic_tools_edit_reload_and_audit_library(tmp_path, monkeypatch, redirect_get_session):
    monkeypatch.setattr(mas_config, "action_permission", "self_modify")
    monkeypatch.setattr(topic_manager_module, "_topic_manager", None)
    monkeypatch.setattr("muika.core.self_mod.manager.get_session", database_module.get_session)
    topic_path = tmp_path / "configs/topics.yml"
    topic_path.parent.mkdir()
    original = "# Keep this comment.\ntopics:\n  - id: first\n    category: trivia\n    concept: original\n"
    topic_path.write_text(original, encoding="utf-8")
    manager = TopicManager()

    added = await topic_tools.topic_add(
        "moon", "trivia", "Moon: a quiet # evening", tags="night,月亮", cooldown_days=21, reason="add"
    )
    assert not isinstance(added, ToolError)
    assert [topic.id for topic in manager.store.get_by_category("trivia")] == ["first", "moon"]
    listed = await topic_tools.topic_list(category="trivia", keyword="月亮", limit=1)
    assert "- moon [trivia] Moon: a quiet # evening" in listed
    assert "- first" not in listed

    updated = await topic_tools.topic_update("moon", concept="A new moon", reason="update")
    assert not isinstance(updated, ToolError)
    moon = next(topic for topic in manager.store.get_by_category("trivia") if topic.id == "moon")
    assert (moon.content, moon.tags, moon.cooldown_days) == ("A new moon", ["night", "月亮"], 21)

    deleted = await topic_tools.topic_delete("moon", reason="delete")
    assert not isinstance(deleted, ToolError)
    assert [topic.id for topic in manager.store.get_by_category("trivia")] == ["first"]
    assert topic_path.read_text(encoding="utf-8") == original
    records = list(await redirect_get_session.scalars(select(SelfModificationORM).order_by(SelfModificationORM.id)))
    assert [(record.action, record.reason, record.layer, record.source) for record in records] == [
        ("topic_add", "add", "topic", "self"),
        ("topic_update", "update", "topic", "self"),
        ("topic_delete", "delete", "topic", "self"),
    ]


@pytest.mark.parametrize(
    ("tool", "arguments", "permission", "content", "message"),
    [
        (topic_tools.topic_list, {}, "self_modify", "topics: wrong\n", "malformed"),
        (
            topic_tools.topic_add,
            {"id": "true", "category": "trivia", "concept": "new", "reason": "add"},
            "self_modify",
            None,
            "special meaning in YAML",
        ),
        (topic_tools.topic_update, {"id": "missing", "reason": "update"}, "self_modify", None, "not found"),
        (topic_tools.topic_delete, {"id": "first", "reason": "delete"}, "self_modify", None, "non-empty"),
        (topic_tools.topic_delete, {"id": "first", "reason": "delete"}, "read_only", None, "disabled"),
        (topic_tools.topic_delete, {"id": "first"}, "self_modify", None, "non-empty 'reason'"),
    ],
    ids=["malformed", "reserved-id", "missing-topic", "last-topic", "disabled", "missing-reason"],
)
async def test_topic_tool_rejection_preserves_library(
    tmp_path, monkeypatch, tool, arguments, permission, content, message
):
    monkeypatch.setattr(mas_config, "action_permission", permission)
    topic_path = tmp_path / "configs/topics.yml"
    topic_path.parent.mkdir()
    original = content or "topics:\n  - id: first\n    category: trivia\n    concept: original\n"
    topic_path.write_text(original, encoding="utf-8")

    result = await tool(**arguments)

    assert isinstance(result, ToolError)
    assert message in result
    assert topic_path.read_text(encoding="utf-8") == original


# ---------------------------------------------------------------------------
# TopicManager.get_next_topic
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_next_topic_active_topic_blocks(tmp_path):
    tm = _manager_with_store(TopicStore(tmp_path / "empty.yml"))
    state = MuikaState(active_topic=ActiveTopicState(topic_id="t", topic_seed="s", topic_type="trivia"))
    assert await tm.get_next_topic(state) is None


@pytest.mark.asyncio
async def test_get_next_topic_event_queue_priority(tmp_path):
    tm = _manager_with_store(TopicStore(tmp_path / "empty.yml"))
    topic = EventTopic(id="e1", source=TopicSource.EVENT, category="news", title="T", content="C")
    tm.enqueue_event(topic)
    chosen = await tm.get_next_topic(MuikaState())
    assert chosen == topic
    assert len(tm._event_queue) == 0


@pytest.mark.asyncio
async def test_get_next_topic_empty_store_none(tmp_path):
    tm = _manager_with_store(TopicStore(tmp_path / "empty.yml"))
    assert await tm.get_next_topic(MuikaState()) is None


@pytest.mark.asyncio
async def test_get_next_topic_weighted_selection(tmp_path, redirect_get_session):
    p = _write_topics(
        tmp_path,
        [
            {"id": "a1", "category": "trivia", "concept": "moon"},
            {"id": "a2", "category": "trivia", "concept": "mind"},
        ],
    )
    tm = _manager_with_store(TopicStore(p))
    # a2 有低互动历史且已过冷却：候选权重必须来自真实历史，而不是测试注入
    await TopicHistoryCRUD.record(redirect_get_session, topic_id="a2", user_engaged=False)
    await TopicHistoryCRUD.record(redirect_get_session, topic_id="a2", user_engaged=False)
    row = await TopicHistoryCRUD.get_by_topic_id(redirect_get_session, "a2")
    assert row is not None and row.use_count == 2 and row.engaged_count == 0
    row.last_used_at = (datetime.now() - timedelta(days=8)).isoformat()
    await redirect_get_session.commit()

    random.seed(20261020)
    chosen_ids = [(await tm.get_next_topic(MuikaState())).id for _ in range(100)]
    assert set(chosen_ids) == {"a1", "a2"}
    assert chosen_ids.count("a1") > chosen_ids.count("a2")
    assert list(tm._recent_categories) == ["trivia", "trivia", "trivia"]


@pytest.mark.asyncio
async def test_get_next_topic_all_cooldown_none(tmp_path, redirect_get_session):
    p = _write_topics(tmp_path, [{"id": "a1", "category": "trivia", "concept": "moon", "cooldown_days": 7}])
    tm = _manager_with_store(TopicStore(p))
    assert tm.store.categories() == ["trivia"]

    await tm.record_topic_used("a1", user_engaged=False)

    assert await tm.get_next_topic(MuikaState()) is None


@pytest.mark.asyncio
async def test_record_topic_used_writes_db(tmp_path, redirect_get_session):
    tm = _manager_with_store(TopicStore(tmp_path / "empty.yml"))
    await tm.record_topic_used("t1", user_engaged=False)
    await tm.record_topic_used("t1", user_engaged=True)

    row = await TopicHistoryCRUD.get_by_topic_id(redirect_get_session, "t1")
    assert row is not None
    assert row.use_count == 2
    assert row.engaged_count == 1
