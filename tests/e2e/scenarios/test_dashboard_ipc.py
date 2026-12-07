"""验证生产面板跨 Core 重启和活动任期的契约。"""

import asyncio
import hashlib
import os
import shutil
import socket
import sys
from contextlib import suppress
from pathlib import Path

import aiohttp
import pytest

from muika.core.code_review import ReviewRecord
from muika.dashboard.contract import INSTANCE_HEADER
from muika.dashboard.service import DashboardService, start_dashboard_http
from muika.ipc import gateway as gateway_module
from muika.ipc.gateway import Gateway
from muika.ipc.protocol import CommandEvent
from tests.e2e.scenarios.test_gateway_sync import connect_core, packet, ready

ROOT = Path(__file__).resolve().parents[3]


def free_port() -> int:
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        return int(reservation.getsockname()[1])


async def test_dashboard_discards_query_from_old_active_term(tmp_path, recorder):
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    gateway = Gateway(tmp_path / "gateway", "127.0.0.1", port, "test-ipc-secret", "dashboard-peer-token")
    await gateway.start()
    service = DashboardService(
        "gateway",
        gateway.bots.adapter_snapshot,
        gateway.dashboard_instance,
        gateway.connection_snapshot,
        forward=gateway.dashboard_forward,
    )
    listener = await start_dashboard_http(service, "dashboard-local-token")
    assert listener is not None
    runner, dashboard_port = listener
    local = f"http://127.0.0.1:{dashboard_port}/api/v1"
    try:
        async with (
            aiohttp.ClientSession(headers={"X-Auth-Token": "test-ipc-secret"}) as business,
            aiohttp.ClientSession(headers={"Authorization": "Bearer dashboard-local-token"}) as panel,
        ):
            async with panel.post(local + "/connections") as response:
                assert response.status == 405
                assert response.headers["Allow"] == "GET"
                assert (await response.json())["code"] == "method_not_allowed"
            async with panel.get(local + "/missing") as response:
                assert response.status == 404
                assert (await response.json())["code"] == "not_found"

            a = await connect_core(business, base, "a")
            first = await ready(a, recorder)
            b = await connect_core(business, base, "b")
            await ready(b, recorder)
            peer_headers = {
                "Authorization": "Bearer dashboard-peer-token",
                "X-Core-Name": "a",
                "X-Node-ID": "a",
                "X-Panel-Protocol": "2",
            }
            peer = await business.ws_connect(base + "/dashboard/cores/v1", headers=peer_headers)
            async with panel.get(local + "/connections") as response:
                initial = await response.json()
            assert initial["activeNode"] == "a" and initial["coreInstance"]
            old = initial["coreInstance"]

            async def query_old() -> int:
                async with panel.get(local + "/core-status", headers={INSTANCE_HEADER: old}) as response:
                    return response.status

            pending = asyncio.create_task(query_old())
            request = await peer.receive_json(timeout=5)
            await a.send_json({"kind": "handoff", "target": "b", "epoch": first["epoch"]})
            while (role := await packet(b, "role", recorder))["active"] != "b":
                pass
            receipt_id = "bd036e73-7b44-406f-ad20-50e5889248e2"

            async def original_receipt() -> dict:
                async with panel.get(local + f"/market/operations/{receipt_id}?nodeId=a") as response:
                    assert response.status == 200
                    return await response.json()

            receipt = asyncio.create_task(original_receipt())
            probe = await peer.receive_json(timeout=5)
            assert probe["operationId"] == "market.operation" and probe["query"] == {"nodeId": "a"}
            await peer.send_json(
                {
                    "requestId": probe["requestId"],
                    "status": 200,
                    "headers": {},
                    "body": {
                        "id": receipt_id,
                        "nodeId": "a",
                        "action": "refresh",
                        "entryId": None,
                        "status": "succeeded",
                        "createdAt": "test",
                        "updatedAt": "test",
                        "message": "done",
                    },
                }
            )
            assert (await receipt)["nodeId"] == "a"
            await b.send_json({"kind": "handoff", "target": "a", "epoch": role["epoch"]})
            while (latest := await packet(a, "role", recorder))["active"] != "a" or latest["epoch"] == first["epoch"]:
                pass
            await peer.send_json({"requestId": request["requestId"], "status": 200, "headers": {}, "body": {}})
            assert await pending == 409

            async with panel.get(local + "/connections") as response:
                current = await response.json()
            assert current["activeNode"] == "a" and current["coreInstance"] != old
            await peer.close()
            await a.close()
            await b.close()
    finally:
        await runner.cleanup()
        await gateway.stop()


def prepare_panel(tmp_path: Path) -> tuple[str, Path, str]:
    node = shutil.which("node")
    webui = ROOT / "webui"
    if not node or not (webui / "node_modules/zod/package.json").is_file():
        pytest.skip("Requires Node and installed WebUI dependencies")
    panel_dir = tmp_path / "webui"
    shutil.copytree(webui, panel_dir, ignore=shutil.ignore_patterns("node_modules", "dist"))
    shutil.copytree(webui / "node_modules/zod", panel_dir / "node_modules/zod")
    (panel_dir / "dist").mkdir()
    (panel_dir / "dist/index.html").write_text("<title>Dashboard integration test</title>", encoding="utf-8")
    assert node is not None
    password = "DashboardTest123!"
    salt = bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**17, r=8, p=1, maxmem=160 * 1024**2, dklen=64)
    auth_dir = tmp_path / "data/webui"
    auth_dir.mkdir(parents=True)
    (auth_dir / "webui-admin.hash").write_text(f"{salt.hex()}:{digest.hex()}\n", encoding="ascii")
    return node, panel_dir, password


async def test_gateway_serves_login_when_dashboard_bind_fails(tmp_path, monkeypatch):
    node, panel_dir, password = prepare_panel(tmp_path)

    async def bind_failed(_service, _token):
        return None

    monkeypatch.setattr(gateway_module, "start_dashboard_http", bind_failed)
    port = free_port()
    env = dict(
        os.environ,
        DATA_DIR=str(tmp_path / "data"),
        MUIKA_WEBUI_ENABLED="1",
        MUIKA_WEBUI_BACKEND="prod",
        MUIKA_WEBUI_NODE=node,
        MUIKA_WEBUI_ROOT=str(panel_dir),
        MUIKA_WEBUI_BIND="127.0.0.1",
        MUIKA_WEBUI_PUBLIC_ORIGIN="",
        MUIKA_WEBUI_PORT=str(port),
        MUIKA_WEBUI_IPC_PORT="1",
        MUIKA_WEBUI_IPC_TOKEN="unused-on-bind-failure",
    )
    monkeypatch.setattr(gateway_module, "_webui_env", lambda: env)
    panel = f"http://127.0.0.1:{port}"
    gateway = asyncio.create_task(gateway_module.run(tmp_path / "gateway", "127.0.0.1", 0))
    try:
        async with aiohttp.ClientSession(
            cookie_jar=aiohttp.CookieJar(unsafe=True), headers={"Origin": panel}
        ) as client:
            async with asyncio.timeout(15):
                while True:
                    if gateway.done():
                        await gateway
                        pytest.fail("Gateway stopped before the panel started")
                    try:
                        async with client.get(panel + "/") as response:
                            assert response.status == 200
                            break
                    except aiohttp.ClientConnectionError:
                        await asyncio.sleep(0.1)
            async with client.post(panel + "/api/auth/login", json={"password": password}) as response:
                assert (await response.json())["status"] == "authenticated"
            async with client.get(panel + "/api/v1/connections") as response:
                assert response.status == 503
                assert (await response.json())["code"] == "unavailable"
    finally:
        gateway.cancel()
        with suppress(asyncio.CancelledError):
            await gateway


async def test_same_webui_login_recovers_after_supervised_core_restart(tmp_path):
    node, panel_dir, password = prepare_panel(tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text(
        "PLAYER_TIMEZONE=Asia/Shanghai\nWEB_SEARCH_PROVIDER=tavily\nWEB_SEARCH_API_KEY=fixture-search-key\n",
        encoding="utf-8",
    )
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates/optional.jinja2").write_text("  {{ missing }}{{ present }}\n\n\n\n尾  ", encoding="utf-8")
    (tmp_path / "templates/slow.jinja2").write_text(
        "{% for outer in range(100000) %}{% for inner in range(100000) %}{% endfor %}{% endfor %}",
        encoding="utf-8",
    )
    models_file = tmp_path / "configs/models.yml"
    models_file.write_text(
        "# Model configuration\npanel-test:\n  provider: _echo  # local provider\n"
        '  model_name: panel-test\n  extra_body: {marker: "existing"}\n',
        encoding="utf-8",
    )
    shutil.copytree(
        ROOT / "muika/builtin_plugins", tmp_path / "muika/builtin_plugins", ignore=shutil.ignore_patterns("__pycache__")
    )

    (tmp_path / "plugins").mkdir()
    marker = tmp_path / "fixture-imported"
    (tmp_path / "plugins/current.py").write_text(
        "from pathlib import Path\nfrom muika.plugin import PluginMetadata\n"
        "Path('fixture-imported').touch()\n"
        "metadata = PluginMetadata(name='Current plugin', description='', usage='')\n",
        encoding="utf-8",
    )
    (tmp_path / "data/disabled_plugins.json").write_text(
        '{"plugins.current":{"name":"Old plugin"},"plugins.gone":{}}',
        encoding="utf-8",
    )
    review = ReviewRecord(
        id="a" * 64,
        kind="workspace",
        payload={},
        owner="missing-task",
        context="",
        permission="write",
        allowed_paths=[],
        status="denied",
        human=True,
    )
    reviews_dir = tmp_path / "data/reviews"
    reviews_dir.mkdir()
    (reviews_dir / f"{review.id}.json").write_text(review.model_dump_json(), encoding="utf-8")
    api_port, bot_port = free_port(), free_port()
    while bot_port == api_port:
        bot_port = free_port()
    panel = f"http://127.0.0.1:{api_port}"
    bot_url = f"http://127.0.0.1:{bot_port}/ws"
    env = dict(
        os.environ,
        PYTHONPATH=str(ROOT),
        GATEWAY_URL="",
        IPC_SECRET="test-ipc-secret",
        DATA_DIR=str(tmp_path / "data"),
        MUIKA_WEBUI_ENABLED="1",
        MUIKA_WEBUI_BACKEND="prod",
        MUIKA_WEBUI_NODE=node,
        MUIKA_WEBUI_ROOT=str(panel_dir),
        MUIKA_SETTINGS_FILE=str(tmp_path / ".env"),
        MUIKA_WEBUI_BIND="127.0.0.1",
        MUIKA_WEBUI_PUBLIC_ORIGIN="",
        MUIKA_WEBUI_PORT=str(api_port),
        ENABLE_AUTO_REFLECTION="false",
        AGENT_MODEL="panel-test",
        SESSION_SUMMARIZE_MODEL="panel-test",
        CODE_REVIEW_MODEL="panel-test",
        MUIKA_LIFECYCLE_DIR="",
        PYTHONIOENCODING="utf-8",
    )
    for key in ("PLAYER_TIMEZONE", "WEB_SEARCH_PROVIDER", "WEB_SEARCH_API_KEY", "PLUGINS_DIR"):
        env.pop(key, None)
    log_path = tmp_path / "supervisor.log"
    with log_path.open("wb") as log:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(ROOT / "core_main.py"),
            "--port",
            str(bot_port),
            cwd=tmp_path,
            env=env,
            stdout=log,
            stderr=log,
        )
        try:
            async with aiohttp.ClientSession(
                cookie_jar=aiohttp.CookieJar(unsafe=True), headers={"Origin": panel}
            ) as client:

                async def connections(previous: str | None) -> str:
                    async with asyncio.timeout(35):
                        while True:
                            async with client.get(panel + "/api/v1/connections") as result:
                                if result.status == 200:
                                    instance = (await result.json())["coreInstance"]
                                    if instance and instance != previous:
                                        return instance
                                elif result.status != 503:
                                    pytest.fail(f"Unexpected topology status {result.status}")
                            await asyncio.sleep(0.15)

                async with asyncio.timeout(35):
                    while True:
                        if process.returncode is not None:
                            pytest.fail(log_path.read_text(encoding="utf-8", errors="replace"))
                        try:
                            async with client.get(panel + "/api/auth/session") as response:
                                if response.status == 200:
                                    break
                        except aiohttp.ClientError:
                            pass
                        await asyncio.sleep(0.15)
                async with client.post(panel + "/api/auth/login", json={"password": password}) as response:
                    assert response.status == 200
                    assert (await response.json())["status"] == "authenticated"
                original = await connections(None)
                async with client.get(panel + "/api/v1/core-status", headers={INSTANCE_HEADER: original}) as response:
                    assert response.status == 200
                    assert (await response.json())["model"] == "panel-test"
                model_url = panel + "/api/v1/models"
                async with client.get(model_url, headers={INSTANCE_HEADER: original}) as response:
                    assert response.status == 200, await response.text()
                    assert (await response.json())["models"][0]["id"] == "panel-test"
                headers = {INSTANCE_HEADER: original}
                async with client.put(
                    panel + f"/api/v1/reviews/{review.id}/decision", headers=headers, json={"decision": "denied"}
                ) as response:
                    assert response.status == 200, await response.text()
                    decision = await response.json()
                    assert decision["taskWake"] == "needs_reconciliation"
                    assert decision["review"]["canDecide"]["reason"] == "already_decided"
                installed = tmp_path / "data/plugin-market/installed.json"
                installed.parent.mkdir(exist_ok=True)
                installed.write_text("{", encoding="utf-8")
                async with client.get(panel + "/api/v1/market", headers=headers) as response:
                    assert response.status == 503, await response.text()
                    assert "插件安装记录" in (await response.json())["message"]
                installed.unlink()
                async with client.patch(
                    model_url + "/panel-test",
                    headers=headers,
                    json={"temperature": 0.42, "secret": {"action": "keep"}},
                ) as response:
                    assert response.status == 200, await response.text()
                    assert (await response.json())["temperature"] == 0.42
                source = models_file.read_text(encoding="utf-8")
                assert "# Model configuration" in source
                assert "provider: _echo  # local provider" in source
                assert 'extra_body: {marker: "existing"}' in source
                models_file.write_text(source.replace("# local provider", "# external edit"), encoding="utf-8")
                async with client.patch(
                    model_url + "/panel-test", headers={**headers, "If-Match": '"old"'}, json={"temperature": 0.5}
                ) as response:
                    assert response.status == 200, await response.text()
                    assert (await response.json())["temperature"] == 0.5
                assert "# external edit" in models_file.read_text(encoding="utf-8")
                async with client.patch(
                    model_url + "/panel-test", headers=headers, json={"provider": "_invalid"}
                ) as response:
                    assert response.status == 422, await response.text()
                async with client.delete(model_url + "/panel-test", headers=headers) as response:
                    assert response.status == 409, await response.text()
                async with client.get(model_url, headers=headers) as response:
                    assert (await response.json())["models"][0]["provider"] == "_echo"
                settings_api = panel + "/api/v1/settings"
                async with client.get(settings_api, headers=headers) as response:
                    assert response.status == 200, await response.text()
                    assert (await response.json())["effective"]["agent_model"] == "panel-test"
                async with client.patch(
                    settings_api, headers=headers, json={"player_timezone": "Asia/Tokyo"}
                ) as response:
                    assert response.status == 200, await response.text()
                    updated = await response.json()
                    assert updated["effective"]["player_timezone"] == "Asia/Shanghai"
                    assert updated["pending"]["player_timezone"] == "Asia/Tokyo"
                    assert updated["changes"]["player_timezone"] == "restart_required"
                async with client.get(panel + "/api/v1/templates", headers=headers) as response:
                    assert response.status == 200, await response.text()
                    catalog = await response.json()
                    assert catalog["persona"]
                    assert all("editable" in template for template in catalog["templates"])
                async with client.get(
                    panel + "/api/v1/templates/data-schema",
                    headers=headers,
                ) as response:
                    assert response.status == 200, await response.text()
                    schema = await response.json()
                    assert any(field["path"] == "state.attention" for field in schema["fields"])
                async with client.get(
                    panel + "/api/v1/templates/source",
                    headers=headers,
                    params={"name": catalog["persona"]},
                ) as response:
                    assert response.status == 200, await response.text()
                    assert (await response.json())["text"]
                async with client.post(
                    panel + "/api/v1/templates",
                    headers=headers,
                    json={"name": "e2e-user.jinja2", "source": "{% if %}"},
                ) as response:
                    assert response.status == 422, await response.text()
                    assert (await response.json())["code"] == "invalid_fields"
                async with client.post(
                    panel + "/api/v1/templates",
                    headers=headers,
                    json={"name": "e2e-user.jinja2", "source": "{{ present }}"},
                ) as response:
                    assert response.status == 201, await response.text()
                async with client.get(
                    panel + "/api/v1/templates/source",
                    headers=headers,
                    params={"name": "e2e-user.jinja2"},
                ) as response:
                    assert response.status == 200, await response.text()
                    assert (await response.json())["text"] == "{{ present }}"
                async with client.put(
                    panel + "/api/v1/templates/source",
                    headers=headers,
                    json={"name": "e2e-user.jinja2", "source": "{{ present }}!"},
                ) as response:
                    assert response.status == 200, await response.text()
                async with client.delete(
                    panel + "/api/v1/templates/e2e-user.jinja2",
                    headers=headers,
                ) as response:
                    assert response.status == 204, await response.text()
                extension_url = panel + "/api/v1/extensions"
                async with client.get(extension_url, headers=headers) as response:
                    assert response.status == 200, await response.text()
                    plugins = {item["id"]: item for item in (await response.json())["items"]}
                    assert "plugins.gone" not in plugins
                    assert not plugins["plugins.current"]["enabled"]
                    assert not plugins["plugins.current"]["loaded"]
                    assert not marker.exists()
                async with client.put(
                    extension_url + "/plugins.current/enabled",
                    headers=headers,
                    json={"enabled": True},
                ) as response:
                    assert response.status == 200, await response.text()
                    assert (await response.json())["name"] == "Current plugin"
                    assert marker.is_file()
                search_config = extension_url + "/muika.builtin_plugins.web_search/config"
                async with client.get(search_config, headers=headers) as response:
                    assert response.status == 200, await response.text()
                    config = await response.json()
                    assert config["hasSecret"] == ["api_key"]
                    assert "fixture-search-key" not in await response.text()
                async with client.put(
                    search_config,
                    headers=headers,
                    json={"values": {"api_key": "must-not-write"}},
                ) as response:
                    assert response.status == 422, await response.text()
                async with client.put(
                    search_config,
                    headers=headers,
                    json={"values": {}, "secrets": {"api_key": {"action": "clear"}}},
                ) as response:
                    assert response.status == 200, await response.text()
                async with client.get(search_config, headers=headers) as response:
                    assert response.status == 200, await response.text()
                    assert (await response.json())["hasSecret"] == []
                for resource in (
                    "session",
                    "diaries",
                    "inner-state",
                    "usage",
                    "extensions",
                    "market",
                    "tasks",
                    "capabilities",
                ):
                    async with client.get(panel + "/api/v1/" + resource, headers=headers) as response:
                        assert response.status == 200, (resource, await response.text())
                async with client.ws_connect(
                    bot_url, headers={"X-Auth-Token": "test-ipc-secret", "X-Client-Name": "dashboard-test"}
                ) as ws:
                    await ws.send_str(CommandEvent(raw=".patch restart").model_dump_json())
                    await ws.receive(timeout=10)
                current = await connections(original)
                async with client.get(panel + "/api/auth/session") as response:
                    assert (await response.json())["status"] == "authenticated"
                async with client.get(panel + "/api/v1/core-status", headers={INSTANCE_HEADER: original}) as response:
                    assert response.status == 409
                async with client.get(settings_api, headers={INSTANCE_HEADER: current}) as response:
                    assert response.status == 200, await response.text()
                    applied = await response.json()
                    assert applied["effective"]["player_timezone"] == "Asia/Tokyo"
                    assert "player_timezone" not in applied["pending"]
                async with client.get(model_url, headers={INSTANCE_HEADER: current}) as response:
                    assert (await response.json())["models"][0]["temperature"] == 0.5
                async with client.get(panel + "/api/v1/core-status", headers={INSTANCE_HEADER: current}) as response:
                    assert response.status == 200
                    assert response.headers[INSTANCE_HEADER] == current
                    assert (await response.json())["model"] == "panel-test"
        except TimeoutError as error:
            raise AssertionError(log_path.read_text(encoding="utf-8", errors="replace")) from error
        finally:
            if process.returncode is None:
                process.terminate()
            await process.wait()
