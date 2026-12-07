"""活动 Core 的模型、运行及会话状态。"""

from pydantic import BaseModel

from .contract import Context, Empty, Operations, Result, declare_operation, timestamp

routes = Operations()


class CoreStatusView(BaseModel):
    model: str
    provider: str
    multimodal: bool
    window: int
    turns: int
    started: int
    sessionStart: str


@declare_operation(routes, "core_status.get", "GET", "/core-status", Empty, Empty, CoreStatusView)
async def core_status_get(ctx: Context, _params: Empty, _body: Empty) -> Result[CoreStatusView]:
    live = ctx.require_core()
    model = live.core.brain.model.config
    memory = live.core.memory
    return Result(
        CoreStatusView(
            model=model.model_name,
            provider=model.provider,
            multimodal=model.multimodal,
            window=model.context_window,
            turns=len(memory.recent_turns),
            started=live.started,
            sessionStart=timestamp(live.core.memory.session.started_at),
        )
    )
