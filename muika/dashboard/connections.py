"""宿主连接与活动 Core 拓扑。"""

from typing import Literal

from pydantic import BaseModel

from .contract import (
    ApiError,
    Context,
    Empty,
    Operations,
    Result,
    declare_operation,
    timestamp,
)

routes = Operations()


class BotView(BaseModel):
    """入口已登记的机器人与最近活动。"""

    name: str
    connectedAt: str
    lastActiveAt: str
    bootstrapped: bool


class NodeView(BaseModel):
    """选举节点与最近心跳。lastSeenAt 是 Unix 毫秒。"""

    name: str
    origin: str
    priority: int
    lastSeenAt: float
    status: Literal["active", "standby", "syncing", "stale"]


class Topology(BaseModel):
    nodes: list[NodeView]
    activeNode: str | None
    epoch: int | None


class ConnectionsView(Topology):
    role: Literal["core", "gateway"]
    bots: list[BotView]
    coreInstance: str | None


@declare_operation(routes, "connections.get", "GET", "/connections", Empty, Empty, ConnectionsView, local=True)
async def connections_get(ctx: Context, _params: Empty, _body: Empty) -> Result[ConnectionsView]:
    if ctx.local_service is None:
        raise ApiError(503, "本机面板服务不可用")
    host = ctx.local_service
    topology = host.topology() if host.topology else Topology(nodes=[], activeNode=None, epoch=None)
    bots = [
        BotView(
            name=item.client_name,
            connectedAt=timestamp(item.connected_at),
            lastActiveAt=timestamp(item.last_active_at),
            bootstrapped=bootstrapped,
        )
        for item, bootstrapped in host.adapters()
    ]
    return Result(
        ConnectionsView(
            nodes=topology.nodes,
            activeNode=topology.activeNode,
            epoch=topology.epoch,
            role=host.role,
            bots=bots,
            coreInstance=host.instance(),
        )
    )
