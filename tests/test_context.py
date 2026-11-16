"""验证模型预算、完整工具交互压缩和超长重试。"""

from asyncio import CancelledError
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from muika.core.memory import MemoryManager
from muika.llm import ModelCompletions, ModelConfig, ModelRequest
from muika.llm._execution import run_conversation
from muika.llm._execution import step as model_step
from muika.llm._retry import LLMRequestError
from muika.llm._schema import (
    FunctionTool,
    ModelMessage,
    ModelStreamCompletions,
    ToolCall,
    ToolResult,
    Usage,
)
from muika.llm.context import (
    ContextCompactor,
    ContextOverflowWarning,
    estimate_tokens,
    input_budget,
    request_tokens,
    split_text,
)
from muika.llm.providers.openai import Openai
from muika.utils.logger import logger


def test_split_preserves_original_without_exceeding_budget():
    from muika.llm.context import estimate_tokens

    source = "一段诗。" * 500 + "\n" + "word " * 1000
    chunks = split_text(source, 700)
    assert "".join(chunks) == source
    assert all(estimate_tokens(chunk) <= 700 for chunk in chunks)


def test_source_is_only_split_after_it_exceeds_the_budget():
    """预算恰好等于全文时不切块；少一 token 才切块，避免为尾部碎片多发摘要请求。"""
    source = "First observation.\n" + "A verified action result. " * 10 + "\nLast line."
    fitting = estimate_tokens(source)
    assert split_text(source, fitting) == [source]
    chunks = split_text(source, fitting - 1)
    assert len(chunks) > 1
    assert "".join(chunks) == source


async def test_tool_group_compaction_keeps_pairing_signatures_and_original_output(
    fake_llm_factory, redirect_get_session
):
    summary_model = fake_llm_factory(
        response=ModelCompletions(text="Verified outcome; the next step is still pending.")
    )
    compactor = ContextCompactor(summary_model)
    config = ModelConfig(provider="_echo", context_window=8192, max_tokens=1024)
    first = ModelMessage(role="assistant", tool_calls=[ToolCall(id="a", name="read", arguments="{}")])
    last = ModelMessage(
        role="assistant",
        content="Continue",
        reasoning="private current reasoning",
        provider_state={"signature": "required"},
        tool_calls=[ToolCall(id="b", name="write", arguments="{}")],
    )
    original = [
        first,
        ModelMessage(role="tool", tool_call_id="a", content="old evidence " * 3000),
        last,
        ModelMessage(role="tool", tool_call_id="b", content="new output " * 3000 + "exact tail"),
    ]
    request = ModelRequest(prompt="Keep the current objective", tools=[FunctionTool(name="write")])
    compacted, through, summary = await compactor.compact_messages(request, original, config)
    assert through == 2 and summary
    assert compacted[1] == last
    assert compacted[2].tool_call_id == "b"
    assert request_tokens(request, compacted) <= input_budget(config)
    assert original[-1].content.endswith("exact tail")
    ref = compacted[-1].content.split("Full tool result: ")[1].split("]")[0]
    memory = MemoryManager()
    full = await memory.read_source(ref, offset=len(original[-1].content) - 20)
    assert "exact tail" in full
    assert "private current reasoning" not in summary


async def test_context_length_retry_does_not_reexecute_tools(monkeypatch, fake_llm_factory):
    model = Openai(
        ModelConfig(provider="openai", model_name="test", api_key="test", context_window=8192, max_tokens=1024)
    )
    summary = fake_llm_factory(response=ModelCompletions(text="Completed once; inspect the retained result."))
    model.compactor = ContextCompactor(summary)
    call = ToolCall(id="write1", name="write_once", arguments="{}")
    requests = []

    async def step(request, messages, *, stream):
        requests.append([item.model_copy(deep=True) for item in messages])
        if len(requests) == 1:
            yield ModelStreamCompletions(
                message=ModelMessage(role="assistant", tool_calls=[call]), stop_reason="tool_calls"
            )
        elif len(requests) == 2:
            raise LLMRequestError("maximum context length exceeded", "context_length", 400)
        else:
            yield ModelStreamCompletions(chunk="Verified.", message=ModelMessage(role="assistant", content="Verified."))

    action = AsyncMock(return_value=ToolResult(text="saved " * 1200))
    monkeypatch.setattr(model, "request_step", step)
    monkeypatch.setattr("muika.llm._execution.execute_call", action)
    chunks = [
        chunk
        async for chunk in run_conversation(
            model, ModelRequest("Perform once", tools=[FunctionTool(name="write_once")]), stream=False
        )
    ]
    assert chunks[-1].chunk == "Verified."
    assert action.await_count == 1 and len(requests) == 3
    assert requests[-1][0].tool_calls[0].id == "write1"
    assert requests[-1][1].tool_call_id == "write1"


async def test_oversized_current_prompt_warns_and_reaches_provider_unchanged(monkeypatch):
    model = Openai(
        ModelConfig(provider="openai", model_name="test", api_key="test", context_window=4096, max_tokens=1024)
    )
    sent = []

    async def step(request, messages, *, stream):
        sent.append(request)
        yield ModelStreamCompletions(chunk="unexpected")

    monkeypatch.setattr(model, "request_step", step)
    request = ModelRequest("当前请求" * 5000)
    with pytest.warns(ContextOverflowWarning):
        result = await model.collect_stream(model_step(model, request, [], stream=model.config.stream))
    assert result.succeed and sent == [request]
    assert sent[0].prompt == "当前请求" * 5000


async def test_new_model_budget_recompresses_saved_summary(redirect_get_session):
    memory = MemoryManager()
    for index in range(12):
        await memory.add_context("user" if index % 2 == 0 else "muika", f"Turn {index}: " + "long thought " * 200)
    memory.snapshot.working_summary = "The earlier saved summary."
    compactor = AsyncMock(spec=ContextCompactor)
    compactor.summarize.return_value = "A shorter source-backed working summary."
    model = SimpleNamespace(
        config=ModelConfig(provider="_echo", context_window=8192, max_tokens=1024), compactor=compactor
    )
    request = ModelRequest(prompt="new question", system="Muika", history=list(memory.recent_turns))
    prepared, history = await memory.prepare_context(model, request, [])
    assert prepared.prompt == "new question"
    assert memory.snapshot.working_summary == "A shorter source-backed working summary."
    assert len(history) < len(request.history)
    assert compactor.summarize.await_count == 1
    assert "The earlier saved summary." in compactor.summarize.await_args.args[0]


@pytest.mark.parametrize("stream", [False, True])
async def test_actual_service_length_rejection_remains_a_failed_response(monkeypatch, stream):
    model = Openai(ModelConfig(provider="openai", model_name="test", api_key="test"))
    calls = []

    async def step(request, messages, *, stream):
        calls.append(request)
        raise LLMRequestError("service context limit", "context_length", 400)
        yield

    monkeypatch.setattr(model, "request_step", step)
    chunks = [chunk async for chunk in run_conversation(model, ModelRequest("current input"), stream=stream)]
    assert len(calls) == 1
    assert not chunks[-1].succeed and "service context limit" in chunks[-1].chunk


@pytest.mark.parametrize(
    "response, error, warning",
    [
        (ModelCompletions(text=""), None, "summary was empty"),
        (ModelCompletions(text="Service unavailable", succeed=False), None, "summary request failed"),
        (None, RuntimeError("Connection closed"), "summary request failed"),
    ],
)
async def test_failed_summary_keeps_complete_tool_protocol(fake_llm_factory, response, error, warning):
    compactor = ContextCompactor(fake_llm_factory(response=response, error=error))
    messages = [
        ModelMessage(role="assistant", tool_calls=[ToolCall(id="old", name="read", arguments="{}")]),
        ModelMessage(role="tool", tool_call_id="old", content="evidence " * 3000),
        ModelMessage(role="assistant", content="Continue from that result."),
    ]
    with pytest.warns(ContextOverflowWarning, match=warning):
        result, through, summary = await compactor.compact_messages(
            ModelRequest("current input"), messages, ModelConfig(provider="_echo", context_window=8192, max_tokens=1024)
        )
    assert result == messages and through == 0 and summary == ""


@pytest.mark.parametrize(
    "response, error",
    [
        (ModelCompletions(text="Service unavailable", succeed=False), None),
        (None, RuntimeError("Connection closed")),
    ],
)
async def test_summary_failure_does_not_block_fitting_primary_request(
    monkeypatch, fake_llm_factory, redirect_get_session, response, error
):
    memory = MemoryManager()
    memory.snapshot.working_summary = "An earlier promise remains open."
    for index in range(8):
        await memory.add_context("user" if index % 2 == 0 else "muika", "past conversation " * 115)
    before = memory.snapshot.model_copy(deep=True)
    request = ModelRequest("My current question", history=list(memory.recent_turns))
    model = Openai(
        ModelConfig(provider="openai", model_name="test", api_key="test", context_window=8192, max_tokens=1024)
    )
    summary_model = fake_llm_factory(response=response, error=error)
    compactor = ContextCompactor(summary_model)
    sent = []

    model.compactor = compactor

    async def step(request, messages, *, stream):
        sent.append(request)
        assert input_budget(model.config) * 0.8 < request_tokens(request) < input_budget(model.config)
        yield ModelStreamCompletions(chunk="I remember your question.")

    monkeypatch.setattr(model, "request_step", step)
    with pytest.warns(ContextOverflowWarning, match="summary request failed"):
        result = await model.collect_stream(
            model_step(model, request, [], stream=model.config.stream, prepare_context=memory.prepare_context)
        )
    assert result.succeed and result.text == "I remember your question."
    assert len(sent) == summary_model.call_count == 1
    assert sent[0].prompt == request.prompt and sent[0].history == request.history
    assert before.working_summary in sent[0].system
    restored = MemoryManager()
    await restored.load()
    assert restored.snapshot.working_summary == before.working_summary
    assert restored.snapshot.latest_dialogue_summary == before.latest_dialogue_summary
    assert restored.snapshot.summary_through == before.summary_through
    assert list(restored.recent_turns) == request.history


async def test_summary_cancellation_propagates(fake_llm_factory):
    compactor = ContextCompactor(fake_llm_factory(error=CancelledError()))
    with pytest.raises(CancelledError):
        await compactor.summarize("An unfinished conversation.", 512)


async def test_summary_above_target_is_used_once_when_it_fits_available_budget(fake_llm_factory):
    summary = "Source-backed outcome. " * 600
    model = fake_llm_factory(response=ModelCompletions(text=summary))
    assert 4096 < estimate_tokens(summary) < 8000
    result = await ContextCompactor(model).summarize("Long evidence. " * 6000, 4096, available_tokens=8000)
    assert result == summary.strip()
    assert model.call_count == 1


async def test_summary_never_uses_a_larger_than_available_result(fake_llm_factory):
    model = fake_llm_factory(response=ModelCompletions(text="Unchanged long summary. " * 700))
    with pytest.warns(ContextOverflowWarning, match="did not fit"):
        result = await ContextCompactor(model).summarize("Long evidence. " * 4000, 1000, available_tokens=2000)
    assert result is None


async def test_model_timing_reports_usage_without_prompt_or_reasoning(monkeypatch):
    model = Openai(ModelConfig(provider="openai", model_name="test", api_key="test"))
    logs = []
    console = []
    debug_sink = logger.add(logs.append, level="DEBUG")
    console_sink = logger.add(console.append, level="INFO")

    async def step(request, messages, *, stream):
        yield ModelStreamCompletions(
            chunk="Visible response",
            message=ModelMessage(role="assistant", reasoning="private reflection"),
            usage=Usage(input_tokens=123, output_tokens=45, cached_tokens=67),
        )

    try:
        monkeypatch.setattr(model, "request_step", step)
        assert (
            await model.collect_stream(model_step(model, ModelRequest("private input"), [], stream=model.config.stream))
        ).succeed
    finally:
        logger.remove(debug_sink)
        logger.remove(console_sink)
    assert not console
    assert any("[Context] within budget" in log and "budget=" in log for log in logs)
    assert any("[Model] request submitted" in log for log in logs)
    assert any(
        "first_chunk_seconds=" in log and "input_tokens=123 output_tokens=45 cached_tokens=67" in log for log in logs
    )
    assert all("private input" not in log and "private reflection" not in log for log in logs)
