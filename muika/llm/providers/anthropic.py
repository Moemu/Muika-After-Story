import json
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from contextlib import AsyncExitStack, aclosing
from typing import Literal, cast

from anthropic import APIStatusError, AsyncAnthropic, transform_schema
from anthropic.types import ContentBlockParam, Message, MessageParam, ToolParam
from anthropic.types.message_create_params import MessageCreateParamsBase
from pydantic import TypeAdapter

from muika.models import Resource

from .. import (
    BaseLLM,
    ModelConfig,
    ModelRequest,
    ModelStreamCompletions,
    Usage,
    register,
)
from .._retry import LLMRequestError, RequestRetry
from .._schema import ModelMessage, StopReason, ToolCall
from ..utils.images import get_file_base64
from ..utils.protocol import stop_reason


@register("anthropic")
class Anthropic(BaseLLM):
    def __init__(self, model_config: ModelConfig) -> None:
        super().__init__(model_config)
        self._require("model_name", "api_key")
        self.client = AsyncAnthropic(
            api_key=self.config.api_key,
            base_url=self.config.api_host or "https://api.anthropic.com",
            timeout=self.config.request_timeout_seconds,
            max_retries=0,
        )

    def _user_blocks(self, text: str, resources: Sequence[Resource]) -> list[ContentBlockParam]:
        """将文本和本地图片转换为用户内容块。"""
        blocks: list[ContentBlockParam] = [{"type": "text", "text": text}] if text.strip() else []
        if self.config.multimodal:
            for resource in resources:
                mime = resource.mimetype
                if resource.type != "image" or not resource.path:
                    continue
                if mime not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
                    continue
                blocks.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": cast(Literal["image/jpeg", "image/png", "image/gif", "image/webp"], mime),
                            "data": get_file_base64(local_path=resource.path),
                        },
                    }
                )
        return blocks

    def _conversation_messages(self, request: ModelRequest, messages: Sequence[ModelMessage]) -> list[MessageParam]:
        """合并相邻的用户内容，确保同批工具结果先于其他内容。"""
        history: list[MessageParam] = []
        user_blocks: list[ContentBlockParam] = []
        resumed: ContentBlockParam = {"type": "text", "text": "[conversation resumed]"}

        def append_assistant(blocks: list[ContentBlockParam]) -> None:
            if not blocks:
                return
            if user_blocks or not history:
                history.append({"role": "user", "content": user_blocks[:] or [resumed]})
                user_blocks.clear()
            history.append({"role": "assistant", "content": blocks})

        for turn in self._normalize_session_turns(request.history):
            if turn.role == "user":
                user_blocks.extend(self._user_blocks(turn.content, turn.resources))
            elif turn.content.strip():
                append_assistant([{"type": "text", "text": turn.content}])

        user_blocks.extend(self._user_blocks(request.prompt, request.resources) or [resumed])
        for item in messages:
            if item.role == "assistant":
                native = item.provider_data.get("anthropic_content")
                if isinstance(native, list) and native:
                    append_assistant(cast(list[ContentBlockParam], native))
                    continue
                blocks: list[ContentBlockParam] = (
                    [{"type": "text", "text": item.content}] if item.content.strip() else []
                )
                for call in item.tool_calls:
                    blocks.append(
                        {"type": "tool_use", "id": call.id, "name": call.name, "input": json.loads(call.arguments)}
                    )
                append_assistant(blocks)
            elif item.role == "tool":
                if item.tool_call_id is None:
                    raise ValueError("Anthropic tool results require a tool call ID.")
                user_blocks.append({"type": "tool_result", "tool_use_id": item.tool_call_id, "content": item.content})
            else:
                user_blocks.extend(
                    self._user_blocks(item.content, [resource.to_resource() for resource in item.resources])
                )
        if user_blocks:
            history.append({"role": "user", "content": user_blocks})
        return history

    def _request_params(self, request: ModelRequest, messages: Sequence[ModelMessage]) -> MessageCreateParamsBase:
        """转换系统提示、工具声明和输出格式。"""
        params: MessageCreateParamsBase = {
            "model": self.config.model_name,
            "max_tokens": self.config.max_tokens,
            "messages": self._conversation_messages(request, messages),
        }
        tools: list[ToolParam] = []
        for tool in request.tools or []:
            function = tool.data()["function"]
            tools.append(
                {
                    "name": function["name"],
                    "description": function.get("description") or "",
                    "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
                }
            )
        if tools:
            params["tools"] = tools
        if self.config.enable_thinking is not None:
            params["thinking"] = {"type": "adaptive"} if self.config.enable_thinking else {"type": "disabled"}
        system = request.system or ""
        if request.format == "json":
            if request.json_schema is None:
                system = (system + "\n\nReturn only valid JSON.").lstrip()
            else:
                schema = request.json_schema
                params["output_config"] = {
                    "format": {
                        "type": "json_schema",
                        "schema": transform_schema(schema.json_schema() if isinstance(schema, TypeAdapter) else schema),
                    }
                }
        if system:
            params["system"] = system
        return params

    @staticmethod
    def _completion(response: Message, *, provider_request_id: str, stream: bool) -> ModelStreamCompletions:
        """保留原生内容块，供后续请求回传签名和完整工具调用。"""
        message = ModelMessage(role="assistant")
        for block in response.content:
            if block.type == "text":
                message.content += block.text
            elif block.type == "thinking":
                message.reasoning += block.thinking
            elif block.type == "tool_use":
                message.tool_calls.append(
                    ToolCall(id=block.id, name=block.name, arguments=json.dumps(block.input, ensure_ascii=False))
                )
        message.provider_data = {
            "anthropic_content": [block.model_dump(mode="json", exclude_none=True) for block in response.content]
        }

        finish = response.stop_reason
        reason: StopReason
        if finish == "model_context_window_exceeded":
            reason = "length"
        elif finish == "refusal":
            reason = "filtered"
        elif finish == "pause_turn" or finish is None:
            reason = "error"
        else:
            reason = stop_reason(finish, has_tools=bool(message.tool_calls))

        cached = response.usage.cache_read_input_tokens or 0
        usage = Usage(
            input_tokens=(response.usage.input_tokens or 0)
            + (response.usage.cache_creation_input_tokens or 0)
            + cached,
            output_tokens=response.usage.output_tokens or 0,
            cached_tokens=cached,
        )
        text = ""
        if reason == "error":
            text = f"Anthropic stopped before completing the response ({finish})."
        elif reason == "filtered":
            text = "Anthropic refused the request."
        elif not stream:
            if message.reasoning:
                text = f"<think>{message.reasoning}</think>"
            text += message.content
        return ModelStreamCompletions(
            chunk=text,
            message=message,
            usage=usage,
            stop_reason=reason,
            succeed=reason not in {"filtered", "error"},
            provider_request_id=provider_request_id,
        )

    async def _stream_step(self, params: MessageCreateParamsBase) -> AsyncGenerator[ModelStreamCompletions, None]:
        """逐块输出文本和思考，并读取 SDK 汇总的最终响应。"""
        thinking = False
        try:
            async with self.client.messages.stream(**params, extra_body=self.config.extra_body) as response:
                async for event in response:
                    if event.type == "message_stop":
                        if thinking:
                            yield ModelStreamCompletions(chunk="</think>")
                        yield self._completion(
                            event.message, provider_request_id=response.request_id or "", stream=True
                        )
                        return
                    part = event.content_block if event.type == "content_block_start" else event
                    if part.type == "thinking" and part.thinking:
                        yield ModelStreamCompletions(chunk=("" if thinking else "<think>") + part.thinking)
                        thinking = True
                    elif part.type == "text" and part.text:
                        yield ModelStreamCompletions(chunk=("</think>" if thinking else "") + part.text)
                        thinking = False
        except APIStatusError as exc:
            if exc.status_code == 200 and exc.type in {"overloaded_error", "rate_limit_error"}:
                raise LLMRequestError(str(exc), "congestion") from exc
            if exc.status_code == 200 and exc.type == "api_error":
                raise LLMRequestError(str(exc), "server") from exc
            raise
        raise LLMRequestError("Anthropic stream ended before message_stop.", "connection")

    async def request_step(
        self, request: ModelRequest, messages: Sequence[ModelMessage], *, stream: bool
    ) -> AsyncGenerator[ModelStreamCompletions, None]:
        params = self._request_params(request, messages)
        if not stream:

            async def send_request() -> Message:
                return await self.client.messages.create(**params, extra_body=self.config.extra_body)

            response = await RequestRetry[Message](self.config).run(send_request)
            yield self._completion(response, provider_request_id=response._request_id or "", stream=False)
            return

        async with AsyncExitStack() as responses:

            async def send_stream() -> AsyncIterator[ModelStreamCompletions]:
                await responses.aclose()
                return await responses.enter_async_context(aclosing(self._stream_step(params)))

            async for chunk in RequestRetry[ModelStreamCompletions](self.config).stream(send_stream):
                yield chunk
