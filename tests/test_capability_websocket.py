import asyncio
import json
from unittest.mock import Mock

from pydantic import TypeAdapter, ValidationError
import pytest
import websockets

from rov_firmware.websocket.message import WebsocketMessage
from rov_firmware.websocket.server import WebsocketServer


def test_obsolete_runtime_messages_are_not_a_second_control_interface():
    adapter = TypeAdapter(WebsocketMessage)
    for kind, payload in [
        ("customAction", "water_sensor"),
        ("setDepthHold", True),
        ("directionVector", [0] * 8),
        ("telemetry", {}),
        ("startRegulatorAutoTuning", None),
        ("cancelRegulatorAutoTuning", None),
    ]:
        with pytest.raises(ValidationError):
            adapter.validate_python({"type": kind, "payload": payload})


def test_real_websocket_catalog_and_correlated_errors(rov_state):
    async def scenario():
        instance = WebsocketServer(rov_state, Mock())
        async with websockets.serve(instance.handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            async with websockets.connect(f"ws://127.0.0.1:{port}") as client:
                await client.send(
                    json.dumps(
                        {
                            "type": "capabilityRequest",
                            "payload": {
                                "version": 1,
                                "requestId": "catalog",
                                "operation": "catalog.get",
                                "params": {},
                            },
                        }
                    )
                )
                async with asyncio.timeout(5):
                    while True:
                        frame = json.loads(await client.recv())
                        assert frame["type"] not in ("telemetry", "statusUpdate")
                        if frame["type"] == "capabilityResponse":
                            break
                assert frame["payload"]["requestId"] == "catalog"
                assert frame["payload"]["ok"]
                assert frame["payload"]["result"]["samples"]
                # Older apps may still send removed auto-tuning messages.
                for removed in (
                    "startRegulatorAutoTuning",
                    "cancelRegulatorAutoTuning",
                ):
                    await client.send(json.dumps({"type": removed}))
                await client.send(
                    json.dumps(
                        {
                            "type": "capabilityRequest",
                            "payload": {
                                "version": 99,
                                "requestId": "invalid",
                                "operation": "catalog.get",
                                "params": {},
                            },
                        }
                    )
                )
                async with asyncio.timeout(5):
                    while True:
                        frame = json.loads(await client.recv())
                        if frame["type"] == "capabilityResponse":
                            break
                assert frame["payload"]["requestId"] == "invalid"
                assert not frame["payload"]["ok"]
                assert frame["payload"]["error"]["code"] == "invalid_request"
        await instance.capabilities.shutdown()

    asyncio.run(scenario())


def test_connect_starts_with_current_status_and_no_stale_replay(rov_state):
    async def scenario():
        instance = WebsocketServer(rov_state, Mock())
        runtime = instance.capabilities
        assert runtime.samples["rov.thrusterControlReady"].value is False
        rov_state.system_status.thruster_control_ready = True
        runtime.publish("rov.batteryPercentage", 0)
        # Connect before the ordinary status sampling interval expires.
        await runtime.connected()
        initial = runtime.connection_catalog()
        samples = {sample["id"]: sample["value"] for sample in initial["samples"]}
        assert samples["rov.thrusterControlReady"] is True
        assert not runtime.events
        assert not runtime.catalog_changed
        runtime.publish("rov.batteryPercentage", 76)
        assert [event.value for event in runtime.events] == [76]
        await runtime.shutdown()

    asyncio.run(scenario())


def test_silent_connection_releases_operator_for_reconnect(rov_state, monkeypatch):
    serve = websockets.serve

    def loopback(handler, _host, _port, **options):
        # Exercise the real timeout and cleanup path at accelerated intervals.
        assert options["ping_interval"] == 2
        assert options["ping_timeout"] == 6
        assert options["close_timeout"] == 2
        return serve(handler, "127.0.0.1", 0, **{k: v / 20 for k, v in options.items()})

    monkeypatch.setattr(websockets, "serve", loopback)

    async def scenario():
        instance = WebsocketServer(rov_state, Mock())
        await instance.initialize()
        server = instance.server
        assert server is not None
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        try:
            async with websockets.connect(url, proxy=None) as silent:
                await silent.recv()
                silent.transport.pause_reading()
                try:
                    async with asyncio.timeout(3):
                        while instance.client is not None:
                            await asyncio.sleep(0.02)
                    async with websockets.connect(url, proxy=None) as replacement:
                        async with asyncio.timeout(2):
                            while (
                                json.loads(await replacement.recv())["type"] != "config"
                            ):
                                pass
                finally:
                    silent.transport.resume_reading()
        finally:
            server.close()
            await instance.wait_closed()
            await instance.capabilities.shutdown()

    asyncio.run(scenario())
