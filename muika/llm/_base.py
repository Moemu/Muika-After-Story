from __future__ import annotations

from abc import ABC
from copy import deepcopy
from typing import (
    TYPE_CHECKING,
    AsyncGenerator,
    List,
    Literal,
    Sequence,
    Union,
    overload,
)

from ._config import ModelConfig
from ._retry import LLMRequestError
from ._schema import (
    ModelCompletions,
    ModelMessage,
    ModelRequest,
    ModelStreamCompletions,
)

if TYPE_CHECKING:
    from muika.core.memory import SessionTurn

    from .context import ContextCompactor, ContextPreparer


def _stamp_user_turn(turn: "SessionTurn") -> "SessionTurn":
    """
    为真实用户消息附加发送时间戳前缀，让 LLM 能从对话历史读取时间。

    合成占位消息（如 ``[conversation resumed]`` 与开头的空 user 消息）不附加，
    避免每次渲染产生新的 ``datetime.now()`` 而破坏前缀缓存。
    """
    if turn.role == "user" and turn.content:
        # Config imports the LLM package to load ModelConfig.
        from muika.config import mas_config

        turn.content = f"[{mas_config.to_player_time(turn.timestamp):%Y-%m-%d %H:%M:%S}] {turn.content}"
    return turn


class BaseLLM(ABC):
    """
    模型基类，所有模型加载器都必须继承于该类

    内置提供者实现 request_step，共用 ask 的工具循环与用量记录。
    """

    def __init__(self, model_config: ModelConfig) -> None:
        """
        统一在此处声明变量
        """
        self.config = model_config
        """模型配置"""
        self.is_running = False
        self.compactor: ContextCompactor | None = None
        """模型状态"""

    def __init_subclass__(cls, **kwargs):
        """
        对实现类中的 `ask` 函数包装 `record_plugin_usage` 装饰器
        """
        from ._wrapper import record_plugin_usage

        super().__init_subclass__(**kwargs)

        if "ask" not in cls.__dict__ and cls.ask is not BaseLLM.ask:
            return

        original_ask = cls.ask
        decorated_ask = record_plugin_usage(original_ask)
        cls.ask = decorated_ask

    def _require(self, *require_fields: str):
        """
        通用校验方法：检查指定的配置项是否存在，不存在则抛出错误

        :param require_fields: 需要检查的字段名称（字符串）
        """
        missing_fields = [field for field in require_fields if not getattr(self.config, field, None)]
        if missing_fields:
            raise ValueError(f"对于 {self.config.provider} 以下配置是必需的: {', '.join(missing_fields)}")

    @staticmethod
    def _normalize_session_turns(
        turns: Sequence["SessionTurn"],
        *,
        merge_agent=True,
    ) -> List["SessionTurn"]:
        """
        将任意顺序的 SessionTurn 转换为 SDK 可接受的 user/assistant 交替格式。

        规则:
        - agent -> assistant
        - 连续 assistant 合并
        - 连续 user 合并
        """
        from muika.core.memory import SessionTurn

        normalized: List[SessionTurn] = []
        turns = deepcopy(turns)

        for current in turns:

            # agent 归一化
            if merge_agent and current.role == "agent":
                current.role = "user"

            # 处理开头 assistant
            if not normalized and current.role == "muika":
                normalized.append(SessionTurn(role="user", content="[conversation resumed]"))

            # 合并连续相同 role
            if normalized and normalized[-1].role == current.role:
                normalized[-1].content += "\n" + _stamp_user_turn(current).content
                normalized[-1].resources.extend(current.resources)
                continue

            normalized.append(_stamp_user_turn(current))

        # 保证 user 开头
        if normalized and normalized[0].role != "user":
            normalized.insert(
                0,
                SessionTurn(
                    role="user",
                    content="",
                ),
            )

        return normalized

    def _build_messages(self, request: "ModelRequest") -> list:
        """
        构建对话上下文历史的函数
        """
        raise NotImplementedError

    async def collect_stream(
        self,
        stream: AsyncGenerator["ModelStreamCompletions", None],
    ) -> "ModelCompletions":
        """将内部流式响应聚合为完整响应。"""
        completion = ModelCompletions()
        async for chunk in stream:
            if not chunk.succeed:
                completion.succeed = False
                completion.text = chunk.chunk
                completion.stop_reason = chunk.stop_reason
                return completion
            completion.text += chunk.chunk
            completion.usage = chunk.usage
            if chunk.resources:
                completion.resources.extend(r for r in chunk.resources if r not in completion.resources)
            if chunk.message is not None:
                completion.message = chunk.message
            completion.stop_reason = chunk.stop_reason
        return completion

    def request_step(
        self, request: ModelRequest, messages: Sequence[ModelMessage], *, stream: bool
    ) -> AsyncGenerator[ModelStreamCompletions, None]:
        """执行一次提供者请求，不派发工具。"""
        raise NotImplementedError(f"Provider {self.config.provider} does not support step requests")

    async def step(
        self,
        request: ModelRequest,
        messages: Sequence[ModelMessage],
        *,
        prepare_context: ContextPreparer | None = None,
    ) -> ModelCompletions:
        """执行并计量一步；允许任务层在请求及长度重试前持久保存工作上下文。"""
        # 执行层和用量记录依赖插件模块，须在模型注册完成后导入。
        from ._execution import step as run_step
        from ._wrapper import save_model_usage

        try:
            completion = await self.collect_stream(
                run_step(self, request, messages, stream=self.config.stream, prepare_context=prepare_context)
            )
        except LLMRequestError as exc:
            completion = ModelCompletions(text=str(exc), succeed=False, stop_reason="error")
        await save_model_usage(self, completion.usage)
        return completion

    async def run_conversation(
        self, request: ModelRequest, *, stream: bool
    ) -> Union[ModelCompletions, AsyncGenerator[ModelStreamCompletions, None]]:
        """通过共享执行层保持普通 ask 的多步工具行为。"""
        from ._execution import run_conversation

        response = run_conversation(self, request, stream=stream)
        if stream:
            return response
        return await self.collect_stream(response)

    @overload
    async def ask(self, request: "ModelRequest", *, stream: Literal[False] = False) -> "ModelCompletions": ...

    @overload
    async def ask(
        self, request: "ModelRequest", *, stream: Literal[True] = True
    ) -> AsyncGenerator["ModelStreamCompletions", None]: ...

    async def ask(
        self, request: "ModelRequest", *, stream: bool = False
    ) -> Union["ModelCompletions", AsyncGenerator["ModelStreamCompletions", None]]:
        """
        模型交互询问

        :param request: 模型调用请求体
        :param stream: 是否开启流式对话

        :return: 模型输出体
        """
        return await self.run_conversation(request, stream=stream)
