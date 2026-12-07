"""资源级和字段级的管理能力。"""

from typing import Literal

from pydantic import BaseModel, Field

from .contract import Context, Empty, Operations, Result, declare_operation
from .settings import SettingsValues, managed

routes = Operations()
DisabledReason = Literal[
    "env_managed", "unsupported", "builtin_protected", "review_expired", "already_decided"
]


class Capability(BaseModel):
    available: bool
    reason: DisabledReason | None = None


class CapabilitiesView(BaseModel):
    coreInstance: str
    operations: dict[str, Capability] = Field(description="按 operationId 的可写能力。")
    fields: dict[str, dict[str, Capability]]


@declare_operation(routes, "capabilities.get", "GET", "/capabilities", Empty, Empty, CapabilitiesView)
async def capabilities_get(ctx: Context, _params: Empty, _body: Empty) -> Result[CapabilitiesView]:
    """按当前 Core 和配置所有权说明可用操作。"""
    fields = {
        "/" + name: Capability(available=False, reason="env_managed")
        for name in SettingsValues.model_fields
        if managed(name)
    }
    slots = {
        "/" + slot: Capability(available=False, reason="env_managed")
        for slot in ("persona", "agent")
        if managed(slot + "_template")
    }
    from .registry import dashboard_operations

    operations = {
        op.id: Capability(available=True)
        for op in dashboard_operations().entries.values()
        if op.write
    }
    return Result(
        CapabilitiesView(
            coreInstance=ctx.instance,
            operations=operations,
            fields={"settings.patch": fields, "templates.assign": slots},
        )
    )
