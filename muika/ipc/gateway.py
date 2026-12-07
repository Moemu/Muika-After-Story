"""常驻聊天入口：保存真实活动，协调在线 Core，不运行人格或工具。"""

import argparse
import asyncio
import json
import os
import secrets
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import aiosqlite
from aiohttp import WSMsgType, web
from pydantic import JsonValue, TypeAdapter

from muika.config import mas_config
from muika.core.events import ScheduledTriggerPayload
from muika.dashboard.connections import NodeView, Topology
from muika.dashboard.contract import (
    ApiError,
    AttachmentPermit,
    Context,
    Operation,
    Payload,
    Result,
)
from muika.dashboard.files import attachment_file_response
from muika.dashboard.peer import PEER_PATH, GatewayDashboardPeers
from muika.dashboard.service import DashboardService, start_dashboard_http
from muika.models import AdapterInfo
from muika.runtime.webui import WebuiEnv, start_webui, stop_webui, webui_prod_enabled
from muika.utils.logger import logger

from .attachments import attachment_routes
from .protocol import BotToCoreEvent, BotToCoreMessage, CoreToBotMessage
from .server import CoreWsServer
from .sync_models import MAX_SYNC_BYTES, SYNC_PROTOCOL, Activity, SyncEntry

CORE_TIMEOUT = 15.0


@dataclass
class CoreConnection:
    """已认证 Core 的连接和最近活动，不包含远程执行能力。"""

    name: str
    origin: str
    priority: int
    ws: web.WebSocketResponse
    last_seen: float
    ready: bool = False


class Gateway:
    """复用 Bot IPC，将在线输出与历史同步分开。"""

    def __init__(self, directory: Path, host: str, port: int, secret: str, panel_token: str = "") -> None:
        self.directory, self.secret = directory, secret
        self.bots = CoreWsServer(host, port, secret)
        self.bots.add_routes([web.get("/cores", self._connect), *attachment_routes(directory / "attachments", secret)])
        for kind in ("user_message", "command", "session_bootstrap", "session_end"):
            self.bots.register_handler(kind, self._input)
        self.nodes: dict[str, CoreConnection] = {}
        self._connection_tasks: set[asyncio.Task[web.WebSocketResponse]] = set()
        self.active: str | None = None
        self.epoch = 0
        self._lock = asyncio.Lock()
        self._clock: asyncio.Task[None] | None = None
        self._closing_sockets: set[asyncio.Task[bool]] = set()
        self.db: aiosqlite.Connection
        self.dashboard_peers: GatewayDashboardPeers | None = None
        if panel_token:
            self.dashboard_peers = GatewayDashboardPeers(panel_token, self._dashboard_node, self._dashboard_active)
            self.bots.add_routes([web.get(PEER_PATH, self.dashboard_peers.connect)])

    def _dashboard_node(self, name: str, origin: str) -> CoreConnection | None:
        node = self.nodes.get(name)
        return node if node and node.origin == origin and not node.ws.closed else None

    def _dashboard_active(self) -> tuple[CoreConnection, int] | None:
        node = self.nodes.get(self.active) if self.active is not None else None
        if node and node.ready and not node.ws.closed and time.monotonic() - node.last_seen < CORE_TIMEOUT:
            return node, self.epoch
        return None

    def connection_snapshot(self) -> Topology:
        """复制当前 Core 节点、活动指针与租约状态。"""
        now, wall = time.monotonic(), time.time()
        nodes = []
        for node in self.nodes.values():
            age = now - node.last_seen
            status: Literal["active", "standby", "syncing", "stale"] = "standby"
            if node.ws.closed or age >= CORE_TIMEOUT:
                status = "stale"
            elif not node.ready:
                status = "syncing"
            elif node.name == self.active:
                status = "active"
            nodes.append(
                NodeView(
                    name=node.name,
                    origin=node.origin,
                    priority=node.priority,
                    lastSeenAt=int((wall - age) * 1000),
                    status=status,
                )
            )
        return Topology(nodes=nodes, activeNode=self.active, epoch=self.epoch)

    def dashboard_instance(self) -> str | None:
        return self.dashboard_peers.instance() if self.dashboard_peers else None

    def _receipt_node(self, origin: str) -> tuple[CoreConnection, int]:
        for node in self.nodes.values():
            if node.origin == origin and not node.ws.closed and time.monotonic() - node.last_seen < CORE_TIMEOUT:
                return node, self.epoch
        raise ApiError(503, "原 Core 当前不可用，结果待核对")

    async def dashboard_forward(
        self, op: Operation, args: dict[str, str], body: JsonValue, ctx: Context
    ) -> Result[Payload]:
        if self.dashboard_peers is None:
            raise ApiError(503, "Core 面板通道不可用")
        target = self._receipt_node(args.get("nodeId", "")) if op.id == "market.operation" else None
        result = await self.dashboard_peers.forward(op, args, body, ctx, target)
        if not op.binary:
            return result
        ctx.ensure_instance_unchanged()
        permit = AttachmentPermit.model_validate(result.data)
        root = self.directory / "attachments"
        return Result(attachment_file_response(root, root / permit.sha, args["recordId"], args["index"], permit.mime))

    async def start(self) -> None:
        """恢复活动日志后开放聊天和 Core 连接。"""
        self.directory.mkdir(parents=True, exist_ok=True)
        self.db = await aiosqlite.connect(self.directory / "gateway.db")
        await self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS activity(sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                id TEXT UNIQUE NOT NULL, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS incoming(adapter TEXT, id TEXT, payload TEXT NOT NULL,
                pending INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(adapter, id));
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value INTEGER NOT NULL);
        """)
        async with self.db.execute("SELECT value FROM settings WHERE key='sync_protocol'") as cursor:
            protocol = await cursor.fetchone()
        # 独立库迁移与 aa2e94f12c06.upgrade 保持相同的经历删除和日记水位规则。
        if protocol is None or protocol[0] != int(SYNC_PROTOCOL):
            async with self.db.execute("SELECT sequence, payload FROM activity ORDER BY sequence") as cursor:
                history = [(row[0], json.loads(row[1])) for row in await cursor.fetchall()]
            if any("tasks" in activity or "calls" in activity for _, activity in history):
                archive = self.directory / "activity-before-sync-v2.json"
                if not archive.exists():
                    temporary = archive.with_suffix(".json.tmp")
                    with temporary.open("w", encoding="utf-8") as file:
                        json.dump(history, file, ensure_ascii=False)
                        file.flush()
                        os.fsync(file.fileno())
                    temporary.replace(archive)
                removed = {
                    f"{activity['origin']}:experience:{item['id']}"
                    for _, activity in history
                    for item in activity.get("experiences", [])
                    if (item.get("source") or "").startswith("task_call:")
                }
                retained = {
                    f"{activity['origin']}:experience:{item['id']}"
                    for _, activity in history
                    for item in activity.get("experiences", [])
                    if not (item.get("source") or "").startswith("task_call:")
                }
                for sequence, activity in history:
                    activity.pop("tasks", None)
                    activity.pop("calls", None)
                    obsolete = {
                        f"experience:{item['id']}"
                        for item in activity.get("experiences", [])
                        if (item.get("source") or "").startswith("task_call:")
                    }
                    obsolete.update(ref for ref, source in activity.get("references", {}).items() if source in removed)
                    activity["experiences"] = [
                        item for item in activity.get("experiences", []) if f"experience:{item['id']}" not in obsolete
                    ]
                    for fact in activity.get("facts", []):
                        if obsolete.intersection(fact.get("source_refs", [])):
                            fact["active"] = False
                            fact["source_refs"] = [ref for ref in fact["source_refs"] if ref not in obsolete]
                    for diary in activity.get("diaries", []):
                        diary["source_refs"] = [ref for ref in diary.get("source_refs", []) if ref not in obsolete]
                        watermark = f"experience:{diary['covered_through']}"
                        if watermark in obsolete:
                            origin, _, value = activity["references"][watermark].rpartition(":experience:")
                            candidates = [
                                (int(source.rpartition(":experience:")[2]), source)
                                for source in retained
                                if source.rpartition(":experience:")[0] == origin
                                and int(source.rpartition(":experience:")[2]) <= int(value)
                            ]
                            through, replacement = max(candidates, default=(0, ""))
                            if through:
                                keys = {
                                    int(ref.split(":")[1])
                                    for ref in activity["references"]
                                    if ref.startswith("experience:")
                                }
                                existing = next(
                                    (
                                        int(ref.split(":")[1])
                                        for ref, source in activity["references"].items()
                                        if ref.startswith("experience:") and source == replacement
                                    ),
                                    None,
                                )
                                through = existing if existing is not None else max(keys, default=0) + 1
                                activity["references"][f"experience:{through}"] = replacement
                            diary["covered_through"] = through
                    snapshot = activity.get("snapshot")
                    if snapshot:
                        snapshot["working_summary"], snapshot["summary_through"] = "", 0
                        for intention in snapshot.get("state", {}).get("intentions", []):
                            intention["source_refs"] = [
                                ref for ref in intention.get("source_refs", []) if ref not in obsolete
                            ]
                    activity["references"] = {
                        ref: source for ref, source in activity.get("references", {}).items() if ref not in obsolete
                    }
                    await self.db.execute(
                        "UPDATE activity SET payload=? WHERE sequence=?",
                        (json.dumps(activity, ensure_ascii=False), sequence),
                    )
                await self.db.commit()
                logger.info(
                    f"[Gateway] Archived execution history | activities={len(history)} tool_experiences={len(removed)}"
                )
            await self.db.execute("INSERT OR REPLACE INTO settings VALUES ('sync_protocol', ?)", (int(SYNC_PROTOCOL),))
            await self.db.commit()
        async with self.db.execute("SELECT value FROM settings WHERE key='epoch'") as cursor:
            saved = await cursor.fetchone()
        self.epoch = int(saved[0]) + 1 if saved else 1
        await self._save_epoch(self.epoch)
        await self.bots.start()
        self._clock = asyncio.create_task(self._watch())
        logger.success("[Gateway] Chat and Core connections are ready.")

    async def stop(self) -> None:
        """关闭连接和本地日志，不依赖退出通知交接。"""
        if self.dashboard_peers is not None:
            await self.dashboard_peers.stop()
        if self._clock is not None:
            self._clock.cancel()
            await asyncio.gather(self._clock, return_exceptions=True)
        for node in list(self.nodes.values()):
            await node.ws.close()
        await self.bots.stop()
        await asyncio.gather(*self._connection_tasks, return_exceptions=True)
        await asyncio.gather(*self._closing_sockets, return_exceptions=True)
        await self.db.close()

    async def _save_epoch(self, epoch: int) -> None:
        await self.db.execute("INSERT OR REPLACE INTO settings VALUES ('epoch', ?)", (epoch,))
        await self.db.commit()

    async def _send(self, node: CoreConnection, packet: dict) -> bool:
        """隔离单个连接的发送失败，持久输入留待接管重放。"""
        try:
            await node.ws.send_json(packet)
            return True
        except (OSError, RuntimeError) as exc:
            logger.warning(f"[Gateway] Could not send {packet['kind']} to {node.name}: {exc}")
            node.ready = False
            closing = asyncio.create_task(node.ws.close())
            self._closing_sockets.add(closing)
            closing.add_done_callback(self._closing_sockets.discard)
            return False

    async def _history(self, node: CoreConnection, after: int) -> None:
        async with self.db.execute(
            "SELECT sequence, payload FROM activity WHERE sequence > ? ORDER BY sequence LIMIT 64", (after,)
        ) as cursor:
            rows = list(await cursor.fetchall())
        complete = len(rows) < 64
        size = 0
        for index, row in enumerate(rows):
            size += len(row[1].encode())
            if index and size > MAX_SYNC_BYTES // 2:
                rows, complete = rows[:index], False
                break
        entries = [SyncEntry(gateway_sequence=row[0], activity=Activity.model_validate_json(row[1])) for row in rows]
        await self._send(
            node,
            {
                "kind": "history",
                "entries": [entry.model_dump(mode="json") for entry in entries],
                "complete": complete,
                "through": rows[-1][0] if rows else after,
            },
        )

    async def _elect(self, preferred: str | None = None) -> None:
        available = [
            node
            for node in self.nodes.values()
            if node.ready and not node.ws.closed and time.monotonic() - node.last_seen < CORE_TIMEOUT
        ]
        names = {node.name for node in available}
        chosen = (
            preferred
            if preferred in names
            else (
                self.active
                if self.active in names
                else (max(available, key=lambda node: (node.priority, node.name)).name if available else None)
            )
        )
        if chosen != self.active:
            epoch = self.epoch + 1
            await self._save_epoch(epoch)
            self.active, self.epoch = chosen, epoch
            logger.info(f"[Gateway] Active Core: {self.active}; epoch: {self.epoch}.")
        for node in list(self.nodes.values()):
            if not node.ws.closed:
                await self._send(
                    node, {"kind": "role", "active": self.active, "epoch": self.epoch, "nodes": sorted(names)}
                )
        if self.active is not None:
            async with self.db.execute("SELECT adapter,payload FROM incoming WHERE pending=1 ORDER BY rowid") as cursor:
                for adapter, payload in await cursor.fetchall():
                    if not await self._send(
                        self.nodes[self.active],
                        {"kind": "input", "adapter": adapter, "message": json.loads(payload), "epoch": self.epoch},
                    ):
                        break

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(1)
            try:
                async with self._lock:
                    active = self.nodes.get(self.active) if self.active else None
                    if (active and (not active.ready or time.monotonic() - active.last_seen >= CORE_TIMEOUT)) or (
                        active is None
                        and any(
                            node.ready and not node.ws.closed and time.monotonic() - node.last_seen < CORE_TIMEOUT
                            for node in self.nodes.values()
                        )
                    ):
                        await self._elect()
            except Exception:
                logger.exception("[Gateway] Lease check failed; retrying on the next tick.")

    async def _input(self, message: dict, adapter: AdapterInfo) -> None:
        event: BotToCoreEvent = TypeAdapter(BotToCoreMessage).validate_python(message)
        async with self._lock:
            await self._enqueue(adapter.client_name, event.id, event.model_dump(mode="json"))

    async def _enqueue(self, adapter: str, identifier: str, message: dict) -> None:
        """保存一次输入，重复来源不重新触发；调用者持有入口锁。"""
        result = await self.db.execute(
            "INSERT OR IGNORE INTO incoming(adapter,id,payload) VALUES(?,?,?)",
            (adapter, identifier, json.dumps(message)),
        )
        await self.db.commit()
        if self.active is not None and result.rowcount:
            if adapter != "#reminders":
                self.bots.set_triggering_adapter(adapter)
            await self._send(
                self.nodes[self.active], {"kind": "input", "adapter": adapter, "message": message, "epoch": self.epoch}
            )

    async def _packet(self, node: CoreConnection, message: dict) -> None:
        kind = message["kind"]
        if kind == "history":
            await self._history(node, int(message["after"]))
        elif kind == "heartbeat":
            if self.active is None and node.ready:
                await self._elect()
        elif kind == "ready":
            node.ready = True
            previous = self.nodes.get(self.active) if self.active else None
            prefer = message.get("foreground") or (previous is not None and node.priority > previous.priority)
            await self._elect(node.name if prefer else None)
        elif kind == "publish":
            activities = TypeAdapter(list[Activity]).validate_python(message["activities"])
            entries: list[SyncEntry] = []
            for activity in activities:
                if activity.origin != node.origin:
                    raise ValueError("Activity origin does not match this Core")
                await self.db.execute(
                    "INSERT INTO activity(id,payload) SELECT ?, ? WHERE NOT EXISTS("
                    "SELECT 1 FROM activity WHERE id = ?)",
                    (activity.id, activity.model_dump_json(), activity.id),
                )
                async with self.db.execute("SELECT sequence FROM activity WHERE id=?", (activity.id,)) as cursor:
                    position = await cursor.fetchone()
                    if position is not None:
                        entries.append(SyncEntry(gateway_sequence=position[0], activity=activity))
                for experience in activity.experiences:
                    if experience.source and experience.source.startswith("ipc:"):
                        adapter, identifier = json.loads(experience.source[4:])
                        if adapter == "#reminders":
                            await self.db.execute(
                                "INSERT OR IGNORE INTO incoming(adapter,id,payload,pending) VALUES(?,?,'{}',0)",
                                (adapter, identifier),
                            )
                        await self.db.execute(
                            "UPDATE incoming SET pending=0 WHERE adapter=? AND id=?", (adapter, identifier)
                        )
            await self.db.commit()
            for connection in list(self.nodes.values()):
                if (connection.ready or connection is node) and not connection.ws.closed:
                    await self._send(
                        connection,
                        {
                            "kind": "history",
                            "entries": [entry.model_dump(mode="json") for entry in entries],
                            "complete": True,
                            "through": max((entry.gateway_sequence or 0 for entry in entries), default=0),
                        },
                    )
        elif kind == "reminder":
            payload = TypeAdapter(ScheduledTriggerPayload).validate_python(message["payload"])
            if not payload.source or not payload.source.startswith("ipc:"):
                raise ValueError("A reminder needs a stable occurrence source")
            adapter, identifier = json.loads(payload.source[4:])
            if adapter != "#reminders" or not isinstance(identifier, str) or not identifier:
                raise ValueError("Invalid reminder source")
            await self._enqueue(adapter, identifier, {"type": "scheduled_trigger", "payload": message["payload"]})
        elif kind in {"output", "handoff"}:
            if node.name != self.active or message["epoch"] != self.epoch:
                raise ValueError("Inactive Core")
            if kind == "handoff":
                target = self.nodes.get(message["target"])
                if target is None or not target.ready or time.monotonic() - target.last_seen >= CORE_TIMEOUT:
                    raise ValueError("The requested Core is unavailable")
                await self._elect(target.name)
            else:
                output: CoreToBotMessage = TypeAdapter(CoreToBotMessage).validate_python(message["message"])
                await self.bots.send_to_bot(output, target=message.get("target"))
        else:
            raise ValueError(f"Unsupported Core packet: {kind}")

    async def _connect(self, request: web.Request) -> web.WebSocketResponse:
        if request.headers.get("X-Auth-Token") != self.secret:
            raise web.HTTPUnauthorized()
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=MAX_SYNC_BYTES)
        await ws.prepare(request)
        name, origin = request.headers.get("X-Core-Name", ""), request.headers.get("X-Node-ID", "")
        if request.headers.get("X-Sync-Protocol") != SYNC_PROTOCOL or not name or not origin or name in self.nodes:
            await ws.send_json({"kind": "error", "detail": "Incompatible sync protocol or duplicate Core name"})
            await ws.close()
            return ws
        node = CoreConnection(name, origin, int(request.headers.get("X-Priority", "0")), ws, time.monotonic())
        self.nodes[name] = node
        task = asyncio.current_task()
        assert task is not None
        self._connection_tasks.add(task)
        packets: asyncio.Queue[str | None] = asyncio.Queue()
        consumer = asyncio.create_task(self._consume_packets(packets, node))
        try:
            async for packet in ws:
                if packet.type == WSMsgType.TEXT:
                    node.last_seen = time.monotonic()
                    packets.put_nowait(packet.data)
        finally:
            packets.put_nowait(None)
            try:
                await asyncio.shield(consumer)
            except asyncio.CancelledError:
                await consumer
                raise
            finally:
                try:
                    async with self._lock:
                        self.nodes.pop(name, None)
                        await self._elect()
                finally:
                    self._connection_tasks.discard(task)
                    if self.dashboard_peers is not None:
                        await self.dashboard_peers.disconnect(node)
        return ws

    async def _consume_packets(self, packets: asyncio.Queue[str | None], node: CoreConnection) -> None:
        """按原序处理已接收的数据包，并保留数据库和活动权的入口锁。"""
        try:
            while (raw := await packets.get()) is not None:
                async with self._lock:
                    data: dict = {}
                    try:
                        parsed = json.loads(raw)
                        if not isinstance(parsed, dict):
                            raise ValueError("A Core packet must be an object")
                        data = parsed
                        await self._packet(node, data)
                    except (ValueError, KeyError, TypeError) as exc:
                        await self._send(node, {"kind": "error", "detail": str(exc), "operation": data.get("kind")})
        finally:
            await node.ws.close()


async def run(directory: Path, host: str, port: int) -> None:
    env = _webui_env()
    config = WebuiEnv.from_mapping(env)
    prod = webui_prod_enabled(env)
    gateway = Gateway(directory, host, port, mas_config.ipc_secret, (config.peer_token or "") if prod else "")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
            signals.append(sig)
        except NotImplementedError:
            pass
    await gateway.start()
    dashboard = None
    panel = None
    try:
        if prod:
            for key in ("MUIKA_WEBUI_IPC_PORT", "MUIKA_WEBUI_READY_FILE"):
                env.pop(key, None)
            token = config.ipc_token or secrets.token_hex(32)
            service = DashboardService(
                "gateway",
                gateway.bots.adapter_snapshot,
                gateway.dashboard_instance,
                gateway.connection_snapshot,
                forward=gateway.dashboard_forward,
            )
            dashboard = await start_dashboard_http(service, token)
            if dashboard:
                env.update(MUIKA_WEBUI_IPC_PORT=str(dashboard[1]), MUIKA_WEBUI_IPC_TOKEN=token)
        panel = start_webui(Path(__file__).resolve().parents[2], env)
        await stop.wait()
    finally:
        await asyncio.to_thread(stop_webui, panel)
        if dashboard:
            await dashboard[0].cleanup()
        await gateway.stop()
        for sig in signals:
            loop.remove_signal_handler(sig)


def _webui_env() -> dict[str, str]:
    """面板设置来自 .env，但 Gateway 进程本身不把 .env 读进环境。"""
    from dotenv import dotenv_values

    return {**{k: v for k, v in dotenv_values(".env").items() if v is not None}, **os.environ}


def main() -> None:
    """启动常驻聊天入口，使用已有 IPC_SECRET 认证。"""
    parser = argparse.ArgumentParser(description="Muika always-on chat gateway")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--directory", type=Path, default=Path("data/gateway"))
    args = parser.parse_args()
    asyncio.run(run(args.directory, args.host, args.port))


if __name__ == "__main__":
    main()
