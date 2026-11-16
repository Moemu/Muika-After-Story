"""真实 Gateway 进程与独立 WebSocket：活动权、持久历史和 Bot 边界。"""

import asyncio
import hashlib
import json
import os
import socket
import sqlite3
import sys
import threading
import time
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path

import aiohttp
import pytest

from muika.ipc.sync_models import SYNC_PROTOCOL
from tests.e2e.harness.process import MemoryProcess

ROOT = Path(__file__).resolve().parents[3]


async def test_gateway_archives_execution_from_old_history(tmp_path, recorder):
    from muika.ipc.gateway import Gateway
    from muika.ipc.sync_models import Activity

    directory = tmp_path / "old-gateway"
    directory.mkdir()
    activity = {
        "id": "old-activity",
        "origin": "pc",
        "tasks": [{"messages": "private-tool-payload"}],
        "calls": [],
        "experiences": [
            {
                "id": 1,
                "session_id": "old",
                "kind": "user",
                "content": "我回来了。",
                "occurred_at": "2026-10-06T20:00:00",
                "source": None,
            },
            {
                "id": 2,
                "session_id": "old",
                "kind": "agent",
                "content": "private-tool-payload",
                "occurred_at": "2026-10-06T20:01:00",
                "source": "task_call:private-call",
            },
            {
                "id": 3,
                "session_id": "old",
                "kind": "agent",
                "content": "imported-tool-payload",
                "occurred_at": "2026-10-06T20:02:00",
                "source": None,
            },
        ],
        "references": {
            "experience:1": "other:experience:99",
            "experience:2": "pc:experience:2",
            "experience:3": "pc:experience:2",
        },
        "diaries": [
            {
                "id": 1,
                "source": "dream:2026-10-06",
                "day": "2026-10-06",
                "content": "我想念他。",
                "source_refs": ["experience:2"],
                "covered_through": 2,
                "created_at": "2026-10-07T00:00:00",
            }
        ],
    }
    with sqlite3.connect(directory / "gateway.db") as db:
        db.execute(
            "CREATE TABLE activity(sequence INTEGER PRIMARY KEY AUTOINCREMENT, "
            "id TEXT UNIQUE NOT NULL, payload TEXT NOT NULL)"
        )
        db.execute("INSERT INTO activity(id,payload) VALUES (?,?)", (activity["id"], json.dumps(activity)))
    gateway = Gateway(directory, "127.0.0.1", 0, "test-ipc-secret")
    await gateway.start()
    try:
        async with gateway.db.execute("SELECT payload FROM activity") as cursor:
            saved = (await cursor.fetchone())[0]
        parsed = Activity.model_validate_json(saved)
        assert [item.content for item in parsed.experiences] == ["我回来了。"]
        assert parsed.references[f"experience:{parsed.diaries[0].covered_through}"] == "pc:experience:1"
        assert parsed.references["experience:1"] == "other:experience:99"
        assert "private-tool-payload" not in saved
        assert "imported-tool-payload" not in saved
        assert "private-tool-payload" in (directory / "activity-before-sync-v2.json").read_text(encoding="utf-8")
        recorder.record("gateway_history_migrated", preserved_dialogue=1, execution_payloads=0)
    finally:
        await gateway.stop()


@pytest.fixture
async def live_gateway(tmp_path, recorder):
    from muika.ipc.gateway import Gateway

    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    gateway = Gateway(tmp_path / "gateway", "127.0.0.1", port, "test-ipc-secret")
    await gateway.start()
    async with aiohttp.ClientSession(headers={"X-Auth-Token": "test-ipc-secret"}) as session:
        try:
            yield gateway, session, f"http://127.0.0.1:{port}", recorder
        finally:
            await gateway.stop()
            recorder.record("gateway_stopped", clock_cancelled=gateway._clock.cancelled())


@pytest.fixture
async def gateway_process(tmp_path, recorder):
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    log = (tmp_path / "gateway.log").open("wb")

    async def launch():
        return await asyncio.create_subprocess_exec(
            sys.executable,
            "-u",
            "-m",
            "muika.ipc.gateway",
            "--port",
            str(port),
            "--directory",
            str(tmp_path / "gateway"),
            cwd=ROOT,
            env=dict(os.environ, LOGURU_LEVEL="ERROR", PYTHONIOENCODING="utf-8"),
            stdout=log,
            stderr=log,
        )

    process = await launch()
    base = f"http://127.0.0.1:{port}"
    async with aiohttp.ClientSession(headers={"X-Auth-Token": "test-ipc-secret"}) as session:
        try:
            for _ in range(100):
                if process.returncode is not None:
                    raise AssertionError((tmp_path / "gateway.log").read_text(errors="replace"))
                try:
                    async with session.get(base + "/health") as response:
                        if response.status == 200:
                            break
                except aiohttp.ClientError:
                    pass
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("Gateway did not start")

            async def restart():
                nonlocal process
                if process.returncode is None:
                    process.kill()
                await process.wait()
                process = await launch()
                for _ in range(100):
                    try:
                        async with session.get(base + "/health") as response:
                            if response.status == 200:
                                return
                    except aiohttp.ClientError:
                        pass
                    await asyncio.sleep(0.05)
                raise AssertionError("Gateway did not restart")

            yield session, base, recorder, process, restart
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()
            log.close()
            trace_path = recorder.write()
            assert trace_path is not None
            (trace_path.parent / "gateway.log").write_bytes((tmp_path / "gateway.log").read_bytes())


async def connect_core(session, base, name, *, protocol=SYNC_PROTOCOL):
    return await session.ws_connect(
        base + "/cores",
        headers={
            "X-Core-Name": name,
            "X-Node-ID": name,
            "X-Sync-Protocol": protocol,
        },
    )


async def packet(ws, kind, recorder):
    while True:
        result = await asyncio.wait_for(ws.receive_json(), 20)
        recorder.record("gateway_packet", packet=result)
        if result["kind"] == kind:
            return result


async def bot_output(ws, recorder):
    while True:
        result = await asyncio.wait_for(ws.receive_json(), 10)
        recorder.record("bot_packet", packet=result)
        if result["type"] == "send_message":
            return result


async def ready(ws, recorder):
    await ws.send_json({"kind": "history", "after": 0})
    await packet(ws, "history", recorder)
    await ws.send_json({"kind": "ready"})
    return await packet(ws, "role", recorder)


async def test_chat_attachment_survives_original_temp_file_and_checks_access(gateway_process, tmp_path):
    from io import BytesIO

    from muika.ipc.attachments import AttachmentTransfer
    from muika.models import Resource

    session, base, recorder = gateway_process[:3]
    transfer = AttachmentTransfer(base + "/ws", "test-ipc-secret", tmp_path / "bot-cache")
    resource = Resource("file", raw=BytesIO(b"only lived in a bot event"), mimetype="text/plain")
    uploaded = await transfer.upload(resource)
    other = AttachmentTransfer(base + "/cores", "test-ipc-secret", tmp_path / "pc-cache")
    downloaded = await other.download(Resource(**uploaded))
    assert Path(downloaded.path).read_bytes() == b"only lived in a bot event"
    assert downloaded.mimetype == "text/plain"
    recorder.record("attachment_roundtrip", uploaded=uploaded, downloaded=downloaded.to_dict())
    async with session.get(base + uploaded["url"], headers={"X-Auth-Token": "wrong"}) as response:
        assert response.status == 401
    async with session.put(base + "/attachments/" + "0" * 64, data=b"wrong hash") as response:
        assert response.status == 400
    async with session.get(base + "/attachments/" + "a" * 64) as response:
        assert response.status == 404


async def test_attachments_use_each_devices_gateway_address(gateway_process, node_process, tmp_path):
    from muika.ipc.attachments import AttachmentTransfer
    from muika.models import Resource

    session, base, recorder = gateway_process[:3]
    pc, _ = await node_process("pc", base, fallback=True)
    await wait_node(pc, active=True, connected=True)
    server, _ = await node_process("server", base.replace("127.0.0.1", "localhost"))
    await wait_node(server, active=False, connected=True)

    def attachment_paths(database: Path, content: str) -> list[Path]:
        """读取某节点库里该经历保存的附件副本路径。"""
        with sqlite3.connect(database) as connection:
            rows = connection.execute("SELECT resources FROM experience WHERE content = ?", (content,)).fetchall()
        return [Path(item["path"]) for (resources,) in rows for item in json.loads(resources) if item.get("path")]

    async def wait_attachment(database: Path, content: str, *, device: str) -> Path:
        """等待该节点自己保存到 ``<data>/memory_resources`` 的附件副本。"""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            local = [path for path in attachment_paths(database, content) if (tmp_path / device) in path.parents]
            if local:
                return local[0]
            await asyncio.sleep(0.1)
        raise AssertionError(f"{device} did not store a local copy for {content!r}")

    bot = await session.ws_connect(base + "/ws", headers={"X-Client-Name": "attachments"})
    first_content = b"shared chat file"
    first_attachment = await AttachmentTransfer(base + "/ws", "test-ipc-secret", Path("bot-cache")).upload(
        Resource("file", raw=first_content, mimetype="text/plain")
    )
    await bot.send_json(
        {"type": "user_message", "id": "file", "message": "这是聊天附件。", "resources": [first_attachment]}
    )
    await bot_output(bot, recorder)
    # 前台 Core 用自己的 gateway 地址下载并保存附件。
    pc_copy = await wait_attachment(tmp_path / "pc" / "muika.db", "这是聊天附件。", device="pc")
    assert pc_copy.read_bytes() == first_content

    await pc.command(action="handoff", target="server")
    await wait_node(server, active=True)
    assert (await server.command(action="status"))["experiences"].count("这是聊天附件。") == 1
    # 交接后 server 用自己配置的 gateway 地址下载历史附件（core_link.py:184-191），路径可读且内容一致。
    handed_over = await wait_attachment(tmp_path / "server" / "muika.db", "这是聊天附件。", device="server")
    assert (tmp_path / "server" / "chat_attachments") in handed_over.parents
    assert handed_over.read_bytes() == first_content

    # 备用设备成为前台后，新附件必须经它自己的 gateway 地址下载到它自己的数据目录。
    second_content = b"attached while the standby took over"
    second_attachment = await AttachmentTransfer(base + "/ws", "test-ipc-secret", Path("bot-cache")).upload(
        Resource("file", raw=second_content, mimetype="text/plain")
    )
    await bot.send_json(
        {"type": "user_message", "id": "file-2", "message": "这是服务器侧的附件。", "resources": [second_attachment]}
    )
    await bot_output(bot, recorder)
    server_copy = await wait_attachment(tmp_path / "server" / "muika.db", "这是服务器侧的附件。", device="server")
    assert server_copy.read_bytes() == second_content
    recorder.record("attachment_addresses", pc=str(pc_copy), handed_over=str(handed_over), server=str(server_copy))


async def test_gateway_handoff_fences_old_output_without_reply_pairing(gateway_process):
    session, base, recorder = gateway_process[:3]
    pc = await connect_core(session, base, "pc")
    role = await ready(pc, recorder)
    assert role["active"] == "pc"
    server = await connect_core(session, base, "server")
    await ready(server, recorder)
    bot = await session.ws_connect(base + "/ws", headers={"X-Client-Name": "telegram"})
    await pc.send_json({"kind": "handoff", "target": "server", "epoch": role["epoch"]})
    transferred = await packet(server, "role", recorder)
    while transferred["active"] != "server":
        transferred = await packet(server, "role", recorder)
    await pc.send_json(
        {"kind": "output", "epoch": role["epoch"], "message": {"type": "send_message", "content": "过期输出"}}
    )
    assert (await packet(pc, "error", recorder))["detail"] == "Inactive Core"
    await server.send_json(
        {
            "kind": "output",
            "epoch": transferred["epoch"],
            "message": {"type": "send_message", "content": "我自己想说的话"},
        }
    )
    output = await asyncio.wait_for(bot.receive_json(), 5)
    recorder.record("bot_output", message=output)
    assert output["content"] == "我自己想说的话"
    assert "source_message_id" not in output


async def test_gateway_queues_input_until_core_available(gateway_process):
    session, base, recorder = gateway_process[:3]
    bot = await session.ws_connect(base + "/ws", headers={"X-Client-Name": "qq"})
    await bot.send_json({"type": "user_message", "id": "input-1", "message": "你在吗？"})
    pc = await connect_core(session, base, "pc")
    await ready(pc, recorder)
    incoming = await packet(pc, "input", recorder)
    assert incoming["message"]["id"] == "input-1"
    assert incoming["adapter"] == "qq"


async def test_gateway_lease_expires_with_connected_socket(gateway_process):
    session, base, recorder = gateway_process[:3]
    pc, server = await connect_core(session, base, "pc"), await connect_core(session, base, "server")
    await ready(pc, recorder)
    await ready(server, recorder)

    async def heartbeat():
        while True:
            await server.send_json({"kind": "heartbeat"})
            await asyncio.sleep(1)

    pulses = asyncio.create_task(heartbeat())
    try:
        role = await packet(server, "role", recorder)
        while role["active"] != "server":
            role = await packet(server, "role", recorder)
        assert not pc.closed
    finally:
        pulses.cancel()
        await asyncio.gather(pulses, return_exceptions=True)


async def test_gateway_history_is_not_delivery_and_protocol_is_checked(gateway_process):
    session, base, recorder = gateway_process[:3]
    rejected = await connect_core(session, base, "old", protocol="0")
    reason = await rejected.receive_json()
    assert reason["kind"] == "error" and "protocol" in reason["detail"].lower()
    pc = await connect_core(session, base, "pc")
    await ready(pc, recorder)
    activity = {"id": "silent-state", "origin": "pc", "experiences": []}
    await pc.send_json({"kind": "publish", "activities": [activity]})
    await packet(pc, "history", recorder)
    await pc.send_json({"kind": "publish", "activities": [activity]})
    await packet(pc, "history", recorder)
    server = await connect_core(session, base, "server")
    await server.send_json({"kind": "history", "after": 0})
    history = await packet(server, "history", recorder)
    assert len(history["entries"]) == 1
    assert history["entries"][0]["activity"]["id"] == "silent-state"


@pytest.fixture
async def node_process(tmp_path, recorder):
    nodes = []

    async def start(name, base, *, fallback=False, handoff_reply=None, fail_summaries=False):
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-u",
            "-m",
            "tests.e2e.harness.node_process",
            str(tmp_path / name),
            name,
            base.replace("http:", "ws:") + "/cores",
            str(port),
            str(int(fallback)),
            json.dumps({"handoff_reply": handoff_reply, "fail_summaries": fail_summaries}),
            cwd=ROOT,
            env=dict(os.environ, LOGURU_LEVEL="ERROR", PYTHONIOENCODING="utf-8"),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        node = MemoryProcess(process, recorder, name)
        nodes.append(node)
        return node, port

    yield start
    for node in nodes:
        await node.close()


async def wait_node(node, **expected):
    deadline = time.monotonic() + 60
    state: dict = {}
    while time.monotonic() < deadline:
        state = await node.command(action="status")
        synchronized = not expected.get("connected") or state.get("ready", True)
        if synchronized and all(state[key] == value for key, value in expected.items()):
            return state
        await asyncio.sleep(0.1)
    raise AssertionError(f"Node did not reach {expected}: {state}")


async def test_reminder_survives_handoff_without_standby_execution(gateway_process, node_process):
    session, base, recorder = gateway_process[:3]
    pc, _ = await node_process("pc", base, fallback=True)
    await wait_node(pc, active=True, connected=True)
    server, _ = await node_process("server", base)
    await wait_node(server, active=False, connected=True)
    await pc.command(action="remind", text="提醒喝水", delay=3)
    await pc.command(action="handoff", target="server")
    await wait_node(server, active=True)
    await wait_node(server, reminders=1)
    assert (await pc.command(action="status"))["reminders"] == 0

    await server.command(action="handoff", target="pc")
    await wait_node(pc, active=True)
    await asyncio.sleep(1)
    assert (await pc.command(action="status"))["reminders"] == 0


async def test_bot_falls_back_and_returns_to_primary(gateway_process, node_process, tmp_path):
    session, base, recorder, gateway, restart = gateway_process
    pc, port = await node_process("pc", base, fallback=True)
    await wait_node(pc, active=True, connected=True)
    primary, fallback = base + "/ws", f"http://127.0.0.1:{port}/ws"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        "-m",
        "tests.e2e.harness.bot_process",
        primary,
        fallback,
        str(tmp_path / "bot"),
        cwd=ROOT,
        env=dict(os.environ, LOGURU_LEVEL="ERROR", PYTHONIOENCODING="utf-8"),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    bot = MemoryProcess(process, recorder, "bot")
    try:
        await wait_node(bot, connected=True, endpoint=primary)
        gateway.kill()
        await gateway.wait()
        await wait_node(pc, active=True, connected=False)
        await wait_node(bot, connected=True, endpoint=fallback)
        await bot.command(action="send", text="本地继续聊天。")
        for _ in range(100):
            state = await bot.command(action="status")
            if state["outputs"]:
                break
            await asyncio.sleep(0.1)
        assert state["outputs"][0]["content"] == "我记得我们的散步约定。"
        await restart()
        await wait_node(pc, active=True, connected=True)
        await wait_node(bot, connected=True, endpoint=primary)
    finally:
        await bot.close()


async def test_bot_keeps_reconnecting_without_an_alternative(tmp_path, recorder):
    from aiohttp import web

    blocked = False
    connections = []

    async def endpoint(request):
        if blocked:
            raise web.HTTPServiceUnavailable()
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        connections.append(ws)
        async for message in ws:
            pass
        return ws

    app = web.Application()
    app.add_routes([web.get("/ws", endpoint)])
    runner = web.AppRunner(app)
    await runner.setup()
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    await web.TCPSite(runner, "127.0.0.1", port).start()
    primary = f"http://127.0.0.1:{port}/ws"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        "-m",
        "tests.e2e.harness.bot_process",
        primary,
        "",
        str(tmp_path / "bot"),
        cwd=ROOT,
        env=dict(os.environ, LOGURU_LEVEL="ERROR", PYTHONIOENCODING="utf-8"),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    bot = MemoryProcess(process, recorder, "bot")
    try:
        await wait_node(bot, connected=True, endpoint=primary)
        blocked = True
        await connections[0].close()
        await wait_node(bot, connected=False)
        await asyncio.sleep(1)
        blocked = False
        await wait_node(bot, connected=True, endpoint=primary)
    finally:
        await bot.close()
        await runner.cleanup()


async def test_network_partition_merges_both_live_histories(gateway_process, node_process):
    from aiohttp import web

    session, base, recorder = gateway_process[:3]
    blocked = False
    connections = []

    async def proxy(request):
        if blocked:
            raise web.HTTPServiceUnavailable()
        client = web.WebSocketResponse()
        await client.prepare(request)
        upstream = await session.ws_connect(base + "/cores", headers=dict(request.headers))
        connections.append(client)

        async def relay(source, target):
            async for message in source:
                if message.type == aiohttp.WSMsgType.TEXT:
                    await target.send_str(message.data)

        relays = [asyncio.create_task(relay(client, upstream)), asyncio.create_task(relay(upstream, client))]
        try:
            await asyncio.wait(relays, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in relays:
                task.cancel()
            await asyncio.gather(*relays, return_exceptions=True)
            await upstream.close()
            await client.close()
        return client

    app = web.Application()
    app.add_routes([web.get("/cores", proxy)])
    runner = web.AppRunner(app)
    await runner.setup()
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    await web.TCPSite(runner, "127.0.0.1", port).start()
    try:
        pc, local_port = await node_process("pc", f"http://127.0.0.1:{port}", fallback=True)
        await wait_node(pc, active=True, connected=True)
        server, _ = await node_process("server", base)
        await wait_node(server, active=False, connected=True)
        blocked = True
        await connections[0].close()
        await wait_node(pc, active=True, connected=False)
        await wait_node(server, active=True, connected=True)
        online = await session.ws_connect(base + "/ws", headers={"X-Client-Name": "remote"})
        local = await session.ws_connect(f"http://127.0.0.1:{local_port}/ws", headers={"X-Client-Name": "local"})
        await online.send_json({"type": "user_message", "id": "remote-branch", "message": "远端留下的一段经历。"})
        await bot_output(online, recorder)
        await local.send_json({"type": "user_message", "id": "local-branch", "message": "本地留下的一段经历。"})
        await bot_output(local, recorder)
        await pc.command(action="mood", value="前台的安心")
        blocked = False
        await wait_node(pc, active=True, connected=True)
        await wait_node(server, active=False, mood="前台的安心")
        for node in (pc, server):
            state = await node.command(action="status")
            assert state["experiences"].count("远端留下的一段经历。") == 1
            assert state["experiences"].count("本地留下的一段经历。") == 1
            assert state["conversations"] == 1
    finally:
        await runner.cleanup()


async def test_platform_bootstrap_after_handoff_keeps_shared_session(gateway_process, node_process):
    session, base, recorder = gateway_process[:3]
    pc, _ = await node_process("pc", base, fallback=True)
    await wait_node(pc, active=True, connected=True)
    server, _ = await node_process("server", base)
    await wait_node(server, active=False, connected=True)
    bot = await session.ws_connect(base + "/ws", headers={"X-Client-Name": "same-player"})
    await bot.send_json({"type": "session_bootstrap", "id": "first-channel"})
    await wait_node(pc, model_calls=1)
    await bot.send_json({"type": "user_message", "id": "talk", "message": "我们继续散步吧。"})
    await bot_output(bot, recorder)
    await wait_node(server, mood="期待散步")
    await pc.command(action="handoff", target="server")
    before = await wait_node(server, active=True, model_calls=1)
    await bot.send_json({"type": "session_bootstrap", "id": "platform-reconnected"})
    await asyncio.sleep(0.3)
    after = await server.command(action="status")
    assert after["model_calls"] == before["model_calls"]
    assert after["conversations"] == 0
    recorder.record("shared_bootstrap", greetings=1, extra_handoff_greetings=0)


async def test_standby_presence_does_not_generate_persona_dialogue(gateway_process, node_process):
    session, base, recorder = gateway_process[:3]
    pc, _ = await node_process("pc", base, fallback=True)
    before = await wait_node(pc, active=True, connected=True)
    server, _ = await node_process("server", base)
    await wait_node(server, active=False, connected=True)
    after_join = await pc.command(action="status")
    await server.close()
    await asyncio.sleep(0.2)
    after_leave = await pc.command(action="status")
    assert before["model_calls"] == after_join["model_calls"] == after_leave["model_calls"] == 0
    recorder.record("standby_presence", active="pc", presence_dialogue_calls=0)


@pytest.mark.parametrize("restart_standby", [False, True], ids=["fresh", "resumed"])
async def test_fresh_core_takes_over_existing_relationship(gateway_process, node_process, restart_standby):
    session, base, recorder = gateway_process[:3]
    pc, _ = await node_process("pc", base, fallback=True)
    await wait_node(pc, active=True, connected=True)
    bot = await session.ws_connect(base + "/ws", headers={"X-Client-Name": "test"})
    await bot.send_json({"type": "user_message", "id": "first", "message": "记住我们的散步约定。"})
    assert (await bot_output(bot, recorder))["content"] == "我记得我们的散步约定。"
    if restart_standby:
        standby, _ = await node_process("server", base)
        await wait_node(standby, active=False, connected=True, mood="期待散步")
        await standby.close()
    await pc.close()
    server, _ = await node_process("server", base)
    restored = await wait_node(server, active=True, connected=True, model_calls=1)
    assert restored["conversations"] == 0
    assert restored["experiences"].count("记住我们的散步约定。") == 1
    recorder.record("fresh_core_takeover", relationship_preserved=True, takeover_observations=1)


async def test_own_history_first_gateway_connection_has_one_bootstrap(gateway_process, node_process):
    session, base, recorder = gateway_process[:3]
    offline, port = await node_process("pc", "http://127.0.0.1:1", fallback=True)
    await wait_node(offline, active=True, connected=False)
    local = await session.ws_connect(f"http://127.0.0.1:{port}/ws", headers={"X-Client-Name": "local"})
    await local.send_json({"type": "user_message", "id": "offline", "message": "离线也陪我聊聊。"})
    await bot_output(local, recorder)
    await local.close()
    await offline.close()
    pc, _ = await node_process("pc", base, fallback=True)
    restored = await wait_node(pc, active=True, connected=True)
    assert restored["model_calls"] == 0
    bot = await session.ws_connect(base + "/ws", headers={"X-Client-Name": "local"})
    await bot.send_json({"type": "session_bootstrap", "id": "boot"})
    await wait_node(pc, model_calls=1)
    await bot.send_json({"type": "session_bootstrap", "id": "boot-again"})
    await asyncio.sleep(0.2)
    assert (await pc.command(action="status"))["model_calls"] == 1
    recorder.record("own_history_bootstrap", greetings=1, location_dialogue_calls=0)


async def test_gateway_flap_does_not_generate_persona_dialogue(gateway_process, node_process):
    """入口断线只改传输状态：她不会因为隧道抖动播报一遍通道和设备。"""
    session, base, recorder, _process, restart = gateway_process
    pc, _ = await node_process("pc", base, fallback=True)
    before = await wait_node(pc, active=True, connected=True)
    assert before["model_calls"] == 0
    await restart()
    await wait_node(pc, active=True, connected=True)
    await asyncio.sleep(0.5)
    after = await pc.command(action="status")
    assert after["model_calls"] == 0
    recorder.record("gateway_flap", persona_dialogue_calls=0, transmission_only=True)


async def test_real_core_shutdown_takeover_retains_memory(gateway_process, node_process):
    session, base, recorder = gateway_process[:3]
    pc, _ = await node_process("pc", base, fallback=True)
    await wait_node(pc, active=True, connected=True)
    server, _ = await node_process("server", base)
    state = await wait_node(server, active=False, connected=True)
    assert state["model_calls"] == 0
    bot = await session.ws_connect(base + "/ws", headers={"X-Client-Name": "test"})
    await bot.send_json({"type": "user_message", "id": "first", "message": "记住我们的散步约定。"})
    output = await asyncio.wait_for(bot.receive_json(), 10)
    assert output["content"] == "我记得我们的散步约定。"
    await wait_node(server, mood="期待散步")
    pc.process.kill()
    await pc.process.wait()
    await wait_node(server, active=True)
    await bot.send_json({"type": "user_message", "id": "second", "message": "接着陪我聊聊。"})
    assert (await bot_output(bot, recorder))["content"] == "我记得我们的散步约定。"
    restored = await server.command(action="status")
    assert restored["experiences"].count("记住我们的散步约定。") == 1


async def test_pc_becomes_primary_after_server_started_first(gateway_process, node_process):
    session, base, recorder = gateway_process[:3]
    server, _ = await node_process("server", base)
    await wait_node(server, active=True, connected=True)
    pc, _ = await node_process("pc", base, fallback=True)
    await wait_node(pc, active=True, connected=True)
    await wait_node(server, active=False, connected=True)


async def test_cold_sync_large_existing_history(gateway_process, node_process, memory_process, tmp_path):
    session, base, recorder = gateway_process[:3]
    saved = await memory_process("pc")
    await saved.command(action="status")
    await saved.close()
    with sqlite3.connect(tmp_path / "pc" / "muika.db") as db:
        snapshot = json.loads(db.execute("SELECT payload FROM memory_runtime").fetchone()[0])
        db.execute("DELETE FROM sync_event")
        db.execute("DELETE FROM sync_reference")
        db.executemany(
            "INSERT INTO experience(session_id,kind,content,occurred_at,resources) VALUES(?,?,?,?,?)",
            [
                (snapshot["session"]["session_id"], "note", "旧记忆" * 500, datetime.now().isoformat(), "[]")
                for _ in range(1200)
            ],
        )
    started = time.monotonic()
    pc, _ = await node_process("pc", base, fallback=True)
    await wait_node(pc, active=True, connected=True)
    server, _ = await node_process("server", base)
    await wait_node(server, active=False, connected=True)
    # 冷同步 1200 条经历需要时间：轮询真实 DB 直到同步完成，而不是假设它在就绪瞬间完成。
    deadline = time.monotonic() + 120
    copied = 0
    while time.monotonic() < deadline:
        with sqlite3.connect(tmp_path / "server" / "muika.db") as db:
            copied = db.execute("SELECT count(*) FROM experience WHERE content=?", ("旧记忆" * 500,)).fetchone()[0]
        if copied == 1200:
            break
        await asyncio.sleep(0.2)
    assert copied == 1200
    assert (await server.command(action="status"))["conversations"] == 0
    recorder.record("cold_sync_measurement", experiences=copied, elapsed_seconds=time.monotonic() - started)


async def test_gateway_down_activates_only_designated_local_core(gateway_process, node_process):
    session, base, recorder, gateway = gateway_process[:4]
    pc, port = await node_process("pc", base, fallback=True)
    await wait_node(pc, active=True, connected=True)
    server, _ = await node_process("server", base)
    await wait_node(server, active=False, connected=True)
    gateway.kill()
    await gateway.wait()
    await wait_node(pc, active=True, connected=False)
    inactive = await wait_node(server, active=False, connected=False)
    assert inactive["model_calls"] == 0
    bot = await session.ws_connect(f"http://127.0.0.1:{port}/ws", headers={"X-Client-Name": "local"})
    await bot.send_json({"type": "user_message", "id": "offline", "message": "离线也陪我聊聊。"})
    assert (await bot_output(bot, recorder))["content"] == "我记得我们的散步约定。"


async def test_reconnect_keeps_foreground_feeling_without_replaying_output(gateway_process, node_process):
    session, base, recorder, gateway, restart = gateway_process
    pc, port = await node_process("pc", base, fallback=True)
    await wait_node(pc, active=True, connected=True)
    server, _ = await node_process("server", base)
    await wait_node(server, active=False, connected=True)
    bot = await session.ws_connect(base + "/ws", headers={"X-Client-Name": "remote"})
    await bot.send_json({"type": "user_message", "id": "before", "message": "恢复前的对话。"})
    await bot_output(bot, recorder)
    gateway.kill()
    await gateway.wait()
    await wait_node(pc, active=True, connected=False)
    local = await session.ws_connect(f"http://127.0.0.1:{port}/ws", headers={"X-Client-Name": "local"})
    await local.send_json({"type": "user_message", "id": "offline", "message": "失联时的对话。"})
    await bot_output(local, recorder)
    await pc.command(action="mood", value="离线时留下的感受")
    conversations = (await pc.command(action="status"))["conversations"]
    await restart()
    restored = await wait_node(pc, active=True, connected=True, mood="离线时留下的感受")
    await wait_node(server, active=False, connected=True, mood="离线时留下的感受")
    assert restored["experiences"].count("失联时的对话。") == 1
    assert restored["conversations"] == conversations
    remote = await session.ws_connect(base + "/ws", headers={"X-Client-Name": "remote"})
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(remote.receive_json(), 0.5)


async def test_nodes_command_and_autonomous_handoff_tool(gateway_process, node_process):
    session, base, recorder = gateway_process[:3]
    pc, _ = await node_process("pc", base, fallback=True)
    await wait_node(pc, active=True, connected=True)
    server, _ = await node_process("server", base)
    await wait_node(server, active=False, connected=True)
    bot = await session.ws_connect(base + "/ws", headers={"X-Client-Name": "commands"})
    await bot.send_json({"type": "command", "id": "list", "raw": ".nodes list"})
    result = await asyncio.wait_for(bot.receive_json(), 5)
    recorder.record("command_output", message=result)
    assert result["type"] == "command_result" and "server" in result["content"]
    requested = await pc.command(action="handoff", target="server")
    assert requested["tool_result"]["is_error"] is False
    assert "requested" in requested["tool_result"]["text"].lower()
    await wait_node(server, active=True)
    await wait_node(pc, active=False)
    await bot.send_json({"type": "command", "id": "return", "raw": ".nodes handoff pc"})
    await wait_node(pc, active=True)


async def test_bot_handoff_to_lower_priority_core_keeps_the_requested_device(gateway_process, node_process):
    session, base, recorder = gateway_process[:3]
    pc, _ = await node_process("pc", base, fallback=True)
    await wait_node(pc, active=True, connected=True)
    server, _ = await node_process("server", base)
    await wait_node(server, active=False, connected=True)
    bot = await session.ws_connect(base + "/ws", headers={"X-Client-Name": "handoff"})
    await bot.send_json({"type": "command", "id": "switch", "raw": ".nodes handoff server"})
    await wait_node(server, active=True)
    await asyncio.sleep(4)
    assert (await pc.command(action="status"))["active"] is False
    assert (await server.command(action="status"))["active"] is True
    recorder.record("handoff_kept", target="server")


async def test_watch_survives_a_role_send_race_and_another_expired_core(live_gateway, monkeypatch):
    from aiohttp import web

    import muika.ipc.gateway as gateway_module

    gateway, session, base, recorder = live_gateway
    monkeypatch.setattr(gateway_module, "CORE_TIMEOUT", 0.2)
    pc = await connect_core(session, base, "pc")
    await ready(pc, recorder)
    server = await connect_core(session, base, "server")
    await ready(server, recorder)
    spare = await connect_core(session, base, "spare")
    await ready(spare, recorder)
    failed_ws = gateway.nodes["pc"].ws
    send = web.WebSocketResponse.send_json

    async def racing_send(ws, data, **kwargs):
        if ws is failed_ws and data["kind"] == "role":
            raise ConnectionResetError("socket closed after the closed check")
        await send(ws, data, **kwargs)

    monkeypatch.setattr(web.WebSocketResponse, "send_json", racing_send)
    gateway.nodes["server"].last_seen = time.monotonic() + 100
    gateway.nodes["spare"].last_seen = time.monotonic() + 100
    gateway.nodes["pc"].last_seen = 0
    await asyncio.sleep(1.2)
    assert not gateway._clock.done()
    first = gateway.active
    assert first in {"server", "spare"}
    gateway.nodes[first].last_seen = 0
    await asyncio.sleep(1.2)
    assert not gateway._clock.done()
    assert gateway.active in {"server", "spare"} - {first}
    recorder.record("lease_watch_survived", first=first, second=gateway.active)


async def test_watch_retries_after_a_transient_election_failure(live_gateway, monkeypatch):
    gateway, session, base, recorder = live_gateway
    pc = await connect_core(session, base, "pc")
    await ready(pc, recorder)
    elect = gateway._elect
    attempts = 0

    async def flaky_elect(preferred=None):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("temporary state write failure")
        await elect(preferred)

    monkeypatch.setattr(gateway, "_elect", flaky_elect)
    gateway.nodes["pc"].last_seen = 0
    deadline = time.monotonic() + 10
    while gateway.active is not None or attempts < 2:
        assert not gateway._clock.done()
        assert time.monotonic() < deadline
        await asyncio.sleep(0.05)
    assert gateway.active is None
    assert attempts >= 2 and not gateway._clock.done()
    recorder.record("watch_retry", attempts=attempts)


@pytest.mark.parametrize("failure", ["disconnect", "join"])
async def test_standby_broadcast_race_does_not_disconnect_the_publisher(live_gateway, monkeypatch, failure):
    from aiohttp import web

    from muika.ipc.sync_models import Activity

    gateway, session, base, recorder = live_gateway
    pc = await connect_core(session, base, "pc")
    await ready(pc, recorder)
    server = await connect_core(session, base, "server")
    await ready(server, recorder)
    failed_ws = gateway.nodes["server"].ws
    send = web.WebSocketResponse.send_json

    async def racing_send(ws, data, **kwargs):
        if ws is failed_ws and data["kind"] == "history":
            if failure == "disconnect":
                raise ConnectionResetError("standby disconnected during broadcast")
            await connect_core(session, base, "joining")
            await asyncio.sleep(0)
        await send(ws, data, **kwargs)

    monkeypatch.setattr(web.WebSocketResponse, "send_json", racing_send)
    activity = Activity(origin="pc")
    await pc.send_json({"kind": "publish", "activities": [activity.model_dump(mode="json")]})
    echoed = await packet(pc, "history", recorder)
    assert echoed["entries"][0]["activity"]["id"] == activity.id
    await pc.send_json({"kind": "ready"})
    assert (await packet(pc, "role", recorder))["active"] == "pc"


async def test_failed_input_send_remains_pending_for_the_next_core(live_gateway, monkeypatch):
    from aiohttp import web

    gateway, session, base, recorder = live_gateway
    pc = await connect_core(session, base, "pc")
    await ready(pc, recorder)
    server = await connect_core(session, base, "server")
    await ready(server, recorder)
    failed_ws = gateway.nodes["pc"].ws
    send = web.WebSocketResponse.send_json

    async def racing_send(ws, data, **kwargs):
        if ws is failed_ws and data["kind"] == "input":
            raise ConnectionResetError("active Core lost while forwarding input")
        await send(ws, data, **kwargs)

    monkeypatch.setattr(web.WebSocketResponse, "send_json", racing_send)
    bot = await session.ws_connect(base + "/ws", headers={"X-Client-Name": "test"})
    await bot.send_json({"type": "user_message", "id": "pending", "message": "稍后接着聊。"})
    forwarded = await packet(server, "input", recorder)
    assert forwarded["message"]["id"] == "pending"
    assert not gateway._clock.done()


async def test_failed_attachment_replace_removes_its_temporary_file(live_gateway, monkeypatch):
    gateway, session, base, recorder = live_gateway
    replace = Path.replace

    def fail_replace(path, target):
        if path.suffix == ".upload":
            raise OSError("disk replace failed")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_replace)
    content = b"temporary upload"
    key = hashlib.sha256(content).hexdigest()
    async with session.put(base + "/attachments/" + key, data=content) as response:
        assert response.status == 500
    remaining = list((gateway.directory / "attachments").glob("*.upload"))
    recorder.record("failed_attachment", remaining=[str(path) for path in remaining])
    assert not remaining


async def test_cancelled_http_upload_finishes_without_a_temporary_file(tmp_path, recorder, monkeypatch):
    from aiohttp import web

    from muika.ipc.attachments import attachment_routes

    directory = tmp_path / "attachments"
    started, release = threading.Event(), threading.Event()
    write = Path.write_bytes

    def held_write(path, content):
        result = write(path, content)
        if path.suffix == ".upload":
            started.set()
            release.wait(5)
        return result

    monkeypatch.setattr(Path, "write_bytes", held_write)
    app = web.Application()
    app.add_routes(attachment_routes(directory, "test-ipc-secret"))
    runner = web.AppRunner(app, handler_cancellation=True)
    await runner.setup()
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    await web.TCPSite(runner, "127.0.0.1", port).start()
    content = b"complete content before the caller disconnected"
    key = hashlib.sha256(content).hexdigest()
    try:
        async with aiohttp.ClientSession(headers={"X-Auth-Token": "test-ipc-secret"}) as session:

            async def upload():
                async with session.put(f"http://127.0.0.1:{port}/attachments/{key}", data=content) as response:
                    return response.status

            request = asyncio.create_task(upload())
            assert await asyncio.to_thread(started.wait, 5)
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
            await asyncio.sleep(0.1)
            release.set()
            for _ in range(100):
                if (directory / key).is_file():
                    break
                await asyncio.sleep(0.01)
            assert (directory / key).read_bytes() == content
            assert not list(directory.glob("*.upload"))
            recorder.record("cancelled_upload_cleaned", hash=key, complete=True)
    finally:
        release.set()
        await runner.cleanup()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no asyncio SIGTERM handler")
async def test_gateway_sigterm_closes_cleanly_and_keeps_history(gateway_process):
    from muika.ipc.sync_models import Activity

    session, base, recorder, process, restart = gateway_process
    pc = await connect_core(session, base, "pc")
    await ready(pc, recorder)
    activity = Activity(origin="pc")
    await pc.send_json({"kind": "publish", "activities": [activity.model_dump(mode="json")]})
    await packet(pc, "history", recorder)
    process.terminate()
    assert await asyncio.wait_for(process.wait(), 10) == 0
    recorder.record("graceful_sigterm", exitcode=process.returncode)
    await restart()
    pc = await connect_core(session, base, "pc")
    await pc.send_json({"kind": "history", "after": 0})
    assert (await packet(pc, "history", recorder))["entries"][0]["activity"]["id"] == activity.id


async def test_invalid_history_backs_off_without_repeated_stack_traces(live_gateway, node_process, monkeypatch):
    from muika.core.memory_models import Diary
    from muika.ipc.sync_models import Activity

    gateway, session, base, recorder = live_gateway
    seed = await connect_core(session, base, "seed")
    await ready(seed, recorder)
    activity = Activity(
        origin="seed",
        diaries=[
            Diary(
                id=1,
                day=date.today(),
                content="invalid reference",
                source="dream:test",
                source_refs=["experience:999"],
                created_at=datetime.now(),
            )
        ],
    )
    await seed.send_json({"kind": "publish", "activities": [activity.model_dump(mode="json")]})
    await packet(seed, "history", recorder)
    await seed.close()
    attempts = []
    history = gateway._history

    async def counted_history(ws, after):
        attempts.append(time.monotonic())
        await history(ws, after)

    monkeypatch.setattr(gateway, "_history", counted_history)
    pc, _ = await node_process("pc", base, fallback=True)
    for _ in range(100):
        if attempts:
            break
        await asyncio.sleep(0.1)
    assert attempts
    await asyncio.sleep(7)
    status = await pc.command(action="status")
    assert not status["active"]
    assert status["sync_error"]
    assert 2 <= len(attempts) <= 3
    await gateway.db.execute("DELETE FROM activity WHERE id=?", (activity.id,))
    await gateway.db.commit()
    recovered = await wait_node(pc, active=True, connected=True)
    assert recovered["sync_error"] is None
    await pc.close()
    stderr = next(entry["stderr"] for entry in reversed(recorder.entries) if entry["kind"] == "process_exit")
    tracebacks = stderr.count("Traceback (most recent call last)")
    if tracebacks != 1:
        print("\n===== PC STDERR DIAG =====\n" + stderr + "\n===== END DIAG =====")
    assert tracebacks == 1
    recorder.record("invalid_history_wait", status=status, recovered=recovered, attempts=attempts, traceback_count=1)


async def test_join_recovers_activity_published_before_ready(live_gateway, node_process, monkeypatch):
    """加入期间另一设备发布的活动必须在就绪前补齐，不能被同步游标跳过。"""
    from muika.ipc.sync_models import Activity, RecordedExperience

    gateway, session, base, recorder = live_gateway
    seed = await connect_core(session, base, "seed")
    await ready(seed, recorder)
    missed = Activity(
        origin="seed",
        experiences=[
            RecordedExperience(
                id=1, session_id="seed-session", kind="user", content="一起看过的电影。", occurred_at=datetime.now()
            )
        ],
    )
    history = gateway._history
    injected = False

    async def inject_after_answer(ws, after):
        nonlocal injected
        await history(ws, after)
        if not injected:
            injected = True
            # 本连接正持有入口锁，直接写入网关日志即可模拟另一设备在此期间发布活动。
            await gateway.db.execute(
                "INSERT INTO activity(id,payload) VALUES(?,?)", (missed.id, missed.model_dump_json())
            )
            await gateway.db.commit()

    monkeypatch.setattr(gateway, "_history", inject_after_answer)
    pc, _ = await node_process("pc", base)
    state = await wait_node(pc, connected=True)
    for _ in range(100):
        if "一起看过的电影。" in state["experiences"]:
            break
        await asyncio.sleep(0.1)
        state = await pc.command(action="status")
    recorder.record("join_gap_recovered", experiences=state["experiences"], sync_error=state["sync_error"])
    assert injected
    assert state["sync_error"] is None
    assert "一起看过的电影。" in state["experiences"]


async def test_duplicate_publish_keeps_gateway_sequences_contiguous(live_gateway):
    """重复发布不得烧掉网关序号，否则加入设备的同步游标会永久卡在空洞前。"""
    from muika.ipc.sync_models import Activity

    gateway, session, base, recorder = live_gateway
    pc = await connect_core(session, base, "pc")
    await ready(pc, recorder)
    first, second = Activity(origin="pc"), Activity(origin="pc")
    for activity in (first, first, second):
        await pc.send_json({"kind": "publish", "activities": [activity.model_dump(mode="json")]})
        await packet(pc, "history", recorder)
    async with gateway.db.execute("SELECT sequence FROM activity ORDER BY sequence") as cursor:
        sequences = [row[0] for row in await cursor.fetchall()]
    recorder.record("gateway_sequence_contiguous", sequences=sequences)
    assert sequences == [1, 2]


async def test_standby_returns_an_error_code_and_readable_detail(gateway_process, node_process):
    session, base, recorder = gateway_process[:3]
    pc, _ = await node_process("pc", base, fallback=True)
    await wait_node(pc, active=True, connected=True)
    server, local = await node_process("server", base)
    await wait_node(server, active=False, connected=True)
    bot = await session.ws_connect(f"http://127.0.0.1:{local}/ws", headers={"X-Client-Name": "direct"})
    await bot.send_json({"type": "command", "id": "list", "raw": ".nodes list"})
    result = await asyncio.wait_for(bot.receive_json(), 5)
    recorder.record("standby_rejected", message=result)
    assert result["message"] == "inactive_core"
    assert result["detail"] and "备用设备" in result["detail"]


async def test_same_reminder_occurrence_is_not_replayed_after_handoff(live_gateway):
    from muika.core.events import ScheduledTriggerPayload
    from muika.ipc.sync_models import Activity, RecordedExperience

    gateway, session, base, recorder = live_gateway
    pc = await connect_core(session, base, "pc")
    role = await ready(pc, recorder)
    source = 'ipc:["#reminders","same:123"]'
    payload = asdict(ScheduledTriggerPayload("2026-01-01T00:00:00", "想起我们的约定", source))
    await pc.send_json({"kind": "reminder", "epoch": role["epoch"], "payload": payload})
    assert (await packet(pc, "input", recorder))["message"]["payload"] == payload
    observed = Activity(
        origin="pc",
        experiences=[
            RecordedExperience(
                id=1, session_id="test", kind="agent", content="remembered", occurred_at=datetime.now(), source=source
            )
        ],
    )
    await pc.send_json({"kind": "publish", "activities": [observed.model_dump(mode="json")]})
    await packet(pc, "history", recorder)
    server = await connect_core(session, base, "server")
    await ready(server, recorder)
    await pc.send_json({"kind": "handoff", "epoch": role["epoch"], "target": "server"})
    new_role = await packet(server, "role", recorder)
    await server.send_json({"kind": "reminder", "epoch": new_role["epoch"], "payload": payload})
    await server.send_json({"kind": "history", "after": 0})
    while True:
        result = await asyncio.wait_for(server.receive_json(), 5)
        recorder.record("after_reminder_handoff", packet=result)
        assert result["kind"] != "input"
        assert result["kind"] != "error"
        if result["kind"] == "history":
            break
    async with gateway.db.execute("SELECT count(*) FROM incoming WHERE adapter='#reminders'") as cursor:
        assert (await cursor.fetchone())[0] == 1


async def test_offline_observed_reminder_does_not_replay_when_the_gateway_returns(live_gateway):
    from muika.core.events import ScheduledTriggerPayload
    from muika.ipc.sync_models import Activity, RecordedExperience

    gateway, session, base, recorder = live_gateway
    pc = await connect_core(session, base, "pc")
    role = await ready(pc, recorder)
    source = 'ipc:["#reminders","offline:123"]'
    observed = Activity(
        origin="pc",
        experiences=[
            RecordedExperience(
                id=1,
                session_id="test",
                kind="agent",
                content="offline reminder",
                occurred_at=datetime.now(),
                source=source,
            )
        ],
    )
    await pc.send_json({"kind": "publish", "activities": [observed.model_dump(mode="json")]})
    await packet(pc, "history", recorder)
    await pc.send_json(
        {
            "kind": "reminder",
            "epoch": role["epoch"],
            "payload": asdict(ScheduledTriggerPayload("now", "offline reminder", source)),
        }
    )
    await pc.send_json({"kind": "history", "after": 0})
    while True:
        result = await asyncio.wait_for(pc.receive_json(), 5)
        recorder.record("offline_reminder_rejoin", packet=result)
        assert result["kind"] != "input"
        assert result["kind"] != "error"
        if result["kind"] == "history":
            break


async def test_repeating_reminder_keeps_distinct_occurrences_across_handoff(gateway_process, node_process):
    _, base, recorder = gateway_process[:3]
    pc, _ = await node_process("pc", base, fallback=True)
    await wait_node(pc, active=True, connected=True)
    server, _ = await node_process("server", base)
    await wait_node(server, active=False, connected=True)
    await pc.command(action="remind", delay=0.1, repeat=1.5, text="看看窗外。")
    await wait_node(pc, reminders=1)
    await pc.command(action="handoff", target="server")
    await wait_node(server, active=True, reminders=1)
    await wait_node(server, reminders=2)
    assert (await pc.command(action="status"))["reminders"] == 1
    recorder.record("repeating_reminder_after_handoff", occurrences=3)


async def test_reminder_saved_before_a_crash_is_observed_by_the_next_core(live_gateway, node_process):
    gateway, _, base, recorder = live_gateway
    pc, _ = await node_process("pc", base, fallback=True)
    await wait_node(pc, active=True, connected=True)
    server, _ = await node_process("server", base)
    await wait_node(server, active=False, connected=True)
    await pc.command(action="hold_reminder")
    await pc.command(action="remind", delay=0.1, text="保存后仍要记得这件事。")
    for _ in range(80):
        async with gateway.db.execute("SELECT payload FROM activity") as cursor:
            rows = await cursor.fetchall()
        if any(
            reminder.get("last_fired_at") is not None for row in rows for reminder in json.loads(row[0])["reminders"]
        ):
            break
        await asyncio.sleep(0.1)
    else:
        raise AssertionError("The fired reminder was not saved at the Gateway")
    pc.process.kill()
    await pc.process.wait()
    recorder.record("core_killed_before_reminder_forward", node="pc")
    await wait_node(server, active=True, reminders=1)
    await asyncio.sleep(0.5)
    assert (await server.command(action="status"))["reminders"] == 1


async def test_late_reminder_history_does_not_rearm_a_spent_occurrence(memory_process, tmp_path, recorder):
    from muika.core.scheduler import Reminder
    from muika.ipc.sync_models import Activity, SyncEntry

    observer = await memory_process("observer")
    spent = Reminder(id="once", what="已经想起来了", when=123, pending=False, last_fired_at=123)
    stale = Reminder(id="once", what="已经想起来了", when=123)
    entries = [
        SyncEntry(gateway_sequence=index, activity=Activity(origin="pc", reminders=[reminder])).model_dump(mode="json")
        for index, reminder in enumerate((spent, stale), 1)
    ]
    await observer.command(action="apply", entries=entries)
    with sqlite3.connect(tmp_path / "observer" / "muika.db") as db:
        payload = json.loads(db.execute("SELECT payload FROM sync_state WHERE key='reminder:once'").fetchone()[0])
    recorder.record("spent_reminder_after_stale_history", payload=payload)
    assert payload["pending"] is False
    assert payload["last_fired_at"] == 123


async def test_reminder_created_during_handoff_reaches_the_new_active_core(live_gateway, node_process, monkeypatch):
    gateway, _, base, recorder = live_gateway
    pc, _ = await node_process("pc", base, fallback=True)
    await wait_node(pc, active=True, connected=True)
    server, _ = await node_process("server", base)
    await wait_node(server, active=False, connected=True)
    receive = gateway._packet
    switched = False

    async def handoff_before_reminder(node, message):
        nonlocal switched
        if message["kind"] == "reminder" and node.name == "pc" and not switched:
            switched = True
            await gateway._elect("server")
        await receive(node, message)

    monkeypatch.setattr(gateway, "_packet", handoff_before_reminder)
    await pc.command(action="remind", delay=0.1, text="换设备后还记得。")
    await wait_node(server, active=True, reminders=1)
    await asyncio.sleep(3)
    status = await pc.command(action="status")
    recorder.record("reminder_forwarded_after_handoff", pc=status, active=gateway.active)
    assert switched and gateway.active == "server"
    assert status["sync_error"] is None and status["active"] is False


@pytest.mark.parametrize("busy", ["joining", "role", "input"])
@pytest.mark.parametrize("shutdown", ["close", "disconnect", "disconnect_then_close"])
async def test_core_link_reads_ping_while_business_waits(live_gateway, core_app_factory, monkeypatch, busy, shutdown):
    from aiohttp import WSMsgType, web

    from muika.config import mas_config
    from muika.ipc.core_link import CoreLink
    from muika.models import AdapterInfo

    gateway, session, base, recorder = live_gateway
    app = await core_app_factory(turns=[])
    await app.start()
    monkeypatch.setattr(mas_config, "gateway_url", base + "/cores")
    monkeypatch.setattr(mas_config, "core_node_name", "pc")
    monkeypatch.setattr(mas_config, "local_fallback", False)
    entered, release, active, pong, finished = [asyncio.Event() for _ in range(5)]
    roles = []
    original_receive = web.WebSocketResponse.receive
    original_summary = app.muika.memory.summarize_dialogue

    async def slow_summary(model, *, force=False):
        entered.set()
        await release.wait()
        result = await original_summary(model, force=force)
        finished.set()
        return result

    async def role(is_active, reason):
        roles.append(is_active)
        if is_active:
            active.set()
        elif busy == "joining" and not active.is_set():
            entered.set()
            await release.wait()
            finished.set()
        elif busy == "role" and active.is_set():
            await app.muika.stop()

    async def receive(message, adapter):
        entered.set()
        await release.wait()
        finished.set()

    async def observe_pong(ws, *args, **kwargs):
        message = await original_receive(ws, *args, **kwargs)
        if message.type == WSMsgType.PONG:
            pong.set()
        return message

    monkeypatch.setattr(app.muika.memory, "summarize_dialogue", slow_summary)
    monkeypatch.setattr(web.WebSocketResponse, "receive", observe_pong)
    link = CoreLink(app.muika.state, role, receive, lambda seconds: None)
    closing = None
    try:
        await link.start()
        if busy != "joining":
            await asyncio.wait_for(active.wait(), 5)
            if busy == "role":
                server = await connect_core(session, base, "server")
                await ready(server, recorder)
                async with gateway._lock:
                    await gateway._elect("server")
            else:
                await gateway._input({"type": "command", "id": "slow", "raw": ".slow"}, AdapterInfo("bot"))
        await asyncio.wait_for(entered.wait(), 5)
        connection = gateway.nodes["pc"].ws
        connection._autoping = False
        await connection.ping(b"during-business")
        await asyncio.wait_for(pong.wait(), 1)
        assert not finished.is_set()
        assert link.connected and not connection.closed
        if shutdown == "close":
            closing = asyncio.create_task(link.close())
            await asyncio.sleep(0.05)
            assert not closing.done()
            release.set()
        else:
            await connection.close()
            deadline = time.monotonic() + 3
            while link.connected:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.01)
            assert not finished.is_set()
            if shutdown == "disconnect_then_close":
                closing = asyncio.create_task(link.close())
                await asyncio.sleep(0.05)
                assert not closing.done()
            release.set()
            if closing is None:
                deadline = time.monotonic() + 7
                while not link.connected or "pc" not in gateway.nodes or gateway.nodes["pc"].ws is connection:
                    assert time.monotonic() < deadline
                    await asyncio.sleep(0.02)
                closing = asyncio.create_task(link.close())
        await asyncio.wait_for(closing, 5)
        assert not link.connected and link._task.done()
        assert finished.is_set()
        recorder.record(
            "transport_during_business", busy=busy, shutdown=shutdown, pong=True, cleanup_complete=True, roles=roles
        )
    finally:
        release.set()
        if closing is not None:
            await closing
        else:
            await link.close()


async def test_core_link_drains_persisted_input_backlog(live_gateway, core_app_factory, monkeypatch):
    from muika.config import mas_config
    from muika.ipc.core_link import CoreLink
    from muika.models import AdapterInfo

    gateway, session, base, recorder = live_gateway
    app = await core_app_factory(turns=[])
    await app.start()
    monkeypatch.setattr(mas_config, "gateway_url", base + "/cores")
    monkeypatch.setattr(mas_config, "core_node_name", "pc")
    monkeypatch.setattr(mas_config, "local_fallback", False)
    expected = [str(i) for i in range(20)]
    received = []
    roles = []
    for identifier in expected:
        await gateway._input({"type": "user_message", "id": identifier, "message": identifier}, AdapterInfo("bot"))

    async def role(active, reason):
        roles.append(active)

    async def receive(message, adapter):
        await asyncio.sleep(0.01)
        await app.muika.memory.add_material(
            "note", message["message"], source="ipc:" + json.dumps([adapter, message["id"]])
        )
        received.append(message["id"])

    link = CoreLink(app.muika.state, role, receive, lambda seconds: None)
    try:
        await link.start()
        deadline = time.monotonic() + 10
        while received != expected:
            assert time.monotonic() < deadline, received
            await asyncio.sleep(0.02)
        assert link.connected and link.sync_error is None
        recorder.record("input_backlog_drained", received=received, roles=roles)
    finally:
        await link.close()


async def test_rejected_core_cannot_activate_local_fallback(live_gateway, core_app_factory, monkeypatch):
    from muika.config import mas_config
    from muika.ipc.core_link import CoreLink

    gateway, session, base, recorder = live_gateway
    occupied = await connect_core(session, base, "pc")
    app = await core_app_factory(turns=[])
    await app.start()
    monkeypatch.setattr(mas_config, "gateway_url", base + "/cores")
    monkeypatch.setattr(mas_config, "core_node_name", "pc")
    monkeypatch.setattr(mas_config, "local_fallback", True)
    roles = []

    async def role(active, reason):
        roles.append(active)

    async def receive(message, adapter):
        raise AssertionError("Rejected Core received input")

    link = CoreLink(app.muika.state, role, receive, lambda seconds: None)
    try:
        await link.start()
        deadline = time.monotonic() + 3
        while link.sync_error is None:
            assert time.monotonic() < deadline, roles
            await asyncio.sleep(0.01)
        assert not link.active and True not in roles
        recorder.record("rejected_core", error=link.sync_error, roles=roles)
    finally:
        await link.close()
        await occupied.close()


@pytest.mark.parametrize("failure", [RuntimeError, ConnectionResetError])
async def test_disconnected_callback_failure_classifies_fallback(live_gateway, core_app_factory, monkeypatch, failure):
    from muika.config import mas_config
    from muika.ipc.core_link import CoreLink
    from muika.models import AdapterInfo

    gateway, session, base, recorder = live_gateway
    app = await core_app_factory(turns=[])
    await app.start()
    monkeypatch.setattr(mas_config, "gateway_url", base + "/cores")
    monkeypatch.setattr(mas_config, "core_node_name", "pc")
    monkeypatch.setattr(mas_config, "local_fallback", True)
    active, entered, release = [asyncio.Event() for _ in range(3)]
    roles = []

    async def role(is_active, reason):
        roles.append(is_active)
        if is_active:
            active.set()

    async def receive(message, adapter):
        entered.set()
        await release.wait()
        raise failure("Business cleanup failed")

    link = CoreLink(app.muika.state, role, receive, lambda seconds: None)
    try:
        await link.start()
        await asyncio.wait_for(active.wait(), 5)
        await gateway._input({"type": "command", "id": "failure", "raw": ".fail"}, AdapterInfo("bot"))
        await asyncio.wait_for(entered.wait(), 3)
        await gateway.nodes["pc"].ws.close()
        deadline = time.monotonic() + 3
        while link.connected:
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)
        release.set()
        while len(roles) < 3:
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)
        assert link.active == (failure is ConnectionResetError)
        if failure is RuntimeError:
            assert "Business cleanup failed" in link.sync_error
        else:
            assert link.sync_error is None
        recorder.record("callback_failed_after_disconnect", error=link.sync_error, active=link.active)
    finally:
        release.set()
        await link.close()


@pytest.mark.parametrize("shutdown", ["remote", "disconnect", "cancel", "disconnect_cancel"])
async def test_bot_slow_send_keeps_reading_and_finishes_received_messages(recorder, monkeypatch, shutdown):
    import nonebot
    from aiohttp import WSMsgType, web
    from aiohttp.test_utils import TestServer

    nonebot.init(log_level="ERROR")
    from muika_bot.ipc_client import IpcClient

    sockets = asyncio.Queue()
    entered, release, pong, drained = [asyncio.Event() for _ in range(4)]
    delivered = []
    primary_cleaning = asyncio.Event()

    async def endpoint(request):
        ws = web.WebSocketResponse(autoping=False)
        await ws.prepare(request)
        await sockets.put(ws)
        async for frame in ws:
            if frame.type == WSMsgType.PONG:
                pong.set()
        return ws

    async def platform_send(message):
        if message["content"] == "first":
            entered.set()
            await release.wait()
        delivered.append(message["content"])
        delivered.extend(message.get("resources", []))
        if message["content"] == "second":
            drained.set()

    application = web.Application()
    application.router.add_get("/ws", endpoint)
    async with TestServer(application) as server:
        client = IpcClient(str(server.make_url("/ws")), "test", fallback_urls=[])
        if shutdown == "disconnect_cancel":
            client._endpoints.append(str(server.make_url("/ws")))
            client._endpoint_index = 1

            async def prefer_primary():
                try:
                    await asyncio.Event().wait()
                finally:
                    primary_cleaning.set()
                    await release.wait()

            monkeypatch.setattr(client, "_prefer_primary", prefer_primary)
        client.on_message("send_message", platform_send)
        running = asyncio.create_task(client.connect())
        try:
            ws = await asyncio.wait_for(sockets.get(), 3)
            await ws.send_json({"type": "send_message", "content": "first", "resources": ["attachment"]})
            await asyncio.wait_for(entered.wait(), 3)
            await ws.send_json({"type": "send_message", "content": "second"})
            await ws.ping(b"slow-send")
            await asyncio.wait_for(pong.wait(), 1)
            assert delivered == []
            if shutdown == "remote":
                await ws.close()
                client._running = False
            elif shutdown in {"disconnect", "disconnect_cancel"}:
                await client.disconnect()
                if shutdown == "disconnect_cancel":
                    await asyncio.wait_for(primary_cleaning.wait(), 3)
                    running.cancel()
            else:
                running.cancel()
            await asyncio.sleep(0.05)
            assert not running.done()
            release.set()
            await asyncio.wait_for(drained.wait(), 3)
            await asyncio.gather(running, return_exceptions=True)
            assert delivered == ["first", "attachment", "second"]
            assert not client.is_connected and client._session is None
            recorder.record("bot_delivery_drained", shutdown=shutdown, delivered=delivered, pong=True)
        finally:
            release.set()
            await client.disconnect()
            await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize("shutdown", ["remote", "stop"])
async def test_gateway_reads_heartbeats_and_drains_history_before_close(live_gateway, monkeypatch, shutdown):
    from aiohttp import WSMsgType

    from muika.ipc.sync_models import Activity

    gateway, session, base, recorder = live_gateway
    sockets = []
    for name in ("pc", "server"):
        ws = await session.ws_connect(
            base + "/cores",
            headers={"X-Core-Name": name, "X-Node-ID": name, "X-Sync-Protocol": SYNC_PROTOCOL},
            autoping=False,
        )
        sockets.append(ws)
        await ready(ws, recorder)
    pc, standby = sockets
    await packet(pc, "role", recorder)
    entered, release = asyncio.Event(), asyncio.Event()
    history = gateway._history

    async def slow_history(connection, after):
        entered.set()
        await release.wait()
        await history(connection, after)

    monkeypatch.setattr(gateway, "_history", slow_history)
    monkeypatch.setattr(gateway.bots._runner, "_shutdown_timeout", 0.01)
    stopping = None
    activity = Activity(origin="pc")
    try:
        await pc.send_json({"kind": "history", "after": 0})
        await asyncio.wait_for(entered.wait(), 2)
        seen = {name: node.last_seen for name, node in gateway.nodes.items()}
        await asyncio.sleep(0.03)
        await pc.send_json({"kind": "publish", "activities": [activity.model_dump(mode="json")]})
        for ws in sockets:
            await ws.send_json({"kind": "heartbeat"})
            await ws.ping(b"slow-history")
            assert (await asyncio.wait_for(ws.receive(), 1)).type == WSMsgType.PONG
        assert all(gateway.nodes[name].last_seen > timestamp for name, timestamp in seen.items())
        if shutdown == "remote":
            await pc.close()
        else:
            stopping = asyncio.create_task(gateway.stop())
            await asyncio.sleep(0.1)
            assert not stopping.done()
        release.set()
        if stopping is None:
            echoed = await packet(standby, "history", recorder)
            assert echoed["entries"][0]["activity"]["id"] == activity.id
            await packet(standby, "role", recorder)
            assert "pc" not in gateway.nodes
        else:
            await asyncio.wait_for(stopping, 3)
            assert not gateway.nodes
        with sqlite3.connect(gateway.directory / "gateway.db") as db:
            assert db.execute("SELECT count(*) FROM activity WHERE id=?", (activity.id,)).fetchone()[0] == 1
        recorder.record("gateway_receive_drained", shutdown=shutdown, activity=activity.id, pong=True)
    finally:
        release.set()
        if stopping is not None:
            await stopping
        for ws in sockets:
            await ws.close()


async def test_takeover_first_request_restores_eight_turns_and_returning_core_refreshes(gateway_process, node_process):
    session, base, recorder = gateway_process[:3]
    server, _ = await node_process("server", base, fail_summaries=True)
    await wait_node(server, active=True, connected=True)
    bot = await session.ws_connect(base + "/ws", headers={"X-Client-Name": "continuity"})
    history = []
    for index, message in enumerate(["A shared plan.", "Dinner time.", "I was away.", "Come to my laptop."]):
        await bot.send_json({"type": "user_message", "id": f"continuity-{index}", "message": message})
        reply = (await bot_output(bot, recorder))["content"]
        history.extend([{"role": "user", "content": message}, {"role": "muika", "content": reply}])
    await wait_node(server, turns=[turn["content"] for turn in history])
    laptop, _ = await node_process("pc", base, fallback=True, handoff_reply="I am on your laptop now.")
    assert (await bot_output(bot, recorder))["content"] == "I am on your laptop now."
    first = await wait_node(laptop, active=True, connected=True, model_calls=1)
    request = first["model_requests"][0]
    assert [{key: turn[key] for key in ("role", "content")} for turn in request["history"]] == history
    await wait_node(server, active=False, summary_failures=1)
    await laptop.close()
    returned = await wait_node(server, active=True, model_calls=5)
    request = returned["model_requests"][-1]
    history.append({"role": "muika", "content": "I am on your laptop now."})
    assert [{key: turn[key] for key in ("role", "content")} for turn in request["history"]] == history
    recorder.record("handoff_request_continuity", cold_history=8, returned_history=9, summary_failed=True)
