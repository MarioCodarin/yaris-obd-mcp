"""End-to-end MCP tool tests in --mock mode over real MCP ClientSession streams."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
import pytest
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

from yaris_obd_mcp.mock_transport import MockELM327Transport
from yaris_obd_mcp.server import create_server


@asynccontextmanager
async def _mock_mcp_session(*, auto_connect: bool = True) -> AsyncIterator[ClientSession]:
    server = create_server(mode="mock", auto_connect=auto_connect)
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        client_read, client_write = client_streams
        server_read, server_write = server_streams

        async with anyio.create_task_group() as tg:
            tg.start_soon(
                server._lowlevel_server.run,
                server_read,
                server_write,
                server._lowlevel_server.create_initialization_options(),
            )
            async with ClientSession(client_read, client_write) as session:
                await session.initialize()
                yield session
                tg.cancel_scope.cancel()


def _parse_tool_json(result) -> dict | list:
    assert not result.is_error, f"Tool returned error: {result.content}"
    if result.structured_content is not None:
        return result.structured_content
    text = "".join(
        block.text for block in result.content if getattr(block, "type", None) == "text"
    )
    return json.loads(text)


@pytest.mark.asyncio
async def test_list_tools_and_connection_lifecycle() -> None:
    async with _mock_mcp_session(auto_connect=False) as session:
        tools_res = await session.list_tools()
        tool_names = {t.name for t in tools_res.tools}
        assert {
            "get_connection_status",
            "scan_ble_adapters",
            "connect_adapter",
            "disconnect_adapter",
            "read_live_telemetry",
            "read_readiness_and_mil",
            "read_ecu_info",
            "scan_all_ecus_dtcs",
            "read_hvac_diagnostics",
            "send_raw_obd_command",
        }.issubset(tool_names)

        # Scan devices
        scan_res = await session.call_tool("scan_ble_adapters", {"timeout_seconds": 1.0})
        devices = _parse_tool_json(scan_res)
        # MCP wraps list[BaseModel] in structuredContent['result'] when applicable
        dev_list = devices["result"] if isinstance(devices, dict) and "result" in devices else devices
        assert len(dev_list) == 1
        assert dev_list[0]["is_probable_obd"] is True

        # Connect -> check status -> disconnect -> verify disconnected error
        conn_status = _parse_tool_json(await session.call_tool("connect_adapter", {}))
        assert conn_status["mode"] == "mock"
        assert conn_status["connected"] is True
        assert conn_status["adapter_voltage"] == "14.2V"
        assert conn_status["vehicle_profile"]["plate"] == "EN921CB"

        disc = _parse_tool_json(await session.call_tool("disconnect_adapter", {}))
        assert disc["connected"] is False

        err_res = await session.call_tool("read_live_telemetry", {"group": "engine"})
        assert err_res.is_error is True


@pytest.mark.asyncio
async def test_read_live_telemetry_baseline_1krfe() -> None:
    async with _mock_mcp_session() as session:
        res = await session.call_tool("read_live_telemetry", {"group": "all"})
        data = _parse_tool_json(res)
        by_pid = {r["pid"]: r for r in data["readings"]}

        assert by_pid["0104"]["value"] == 17.65
        assert by_pid["0105"]["value"] == 55
        assert by_pid["0105"]["status"] == "warming"
        assert by_pid["0106"]["value"] == 4.69
        assert by_pid["0107"]["value"] == -0.78
        assert by_pid["010B"]["value"] == 27
        assert by_pid["010C"]["value"] == 859.0
        assert by_pid["010E"]["value"] == 20.0
        assert by_pid["0111"]["value"] == 14.9
        assert by_pid["0114"]["value"] == 0.62
        assert by_pid["0115"]["value"] == 0.45
        assert by_pid["011F"]["value"] == 70
        assert by_pid["0130"]["value"] == 29
        assert by_pid["0131"]["value"] == 407
        assert by_pid["013C"]["value"] == 193.0
        assert by_pid["0142"]["value"] == 14.15
        assert by_pid["0144"]["value"] == 14.63
        assert by_pid["0144"]["secondary_value"] == 0.995


@pytest.mark.asyncio
async def test_readiness_and_ecu_info() -> None:
    async with _mock_mcp_session() as session:
        readiness = _parse_tool_json(await session.call_tool("read_readiness_and_mil", {}))
        assert readiness["mil_on"] is False
        assert readiness["emissions_dtc_count"] == 0
        assert readiness["warmups_since_clear"] == 29
        assert readiness["distance_since_clear_km"] == 407
        assert readiness["run_time_since_start_s"] == 70

        ecu_info = _parse_tool_json(await session.call_tool("read_ecu_info", {}))
        assert ecu_info["calibration_id"] == "30DA4100"
        assert ecu_info["cvn"] == "0F0D1224"
        assert ecu_info["ecu_name"] == "ECM-EngineControl"
        assert ecu_info["vin"] is None
        assert ecu_info["secondary_ecus"]["abs_vsc"]["part_number"] == "89541-0D170"
        assert ecu_info["secondary_ecus"]["hvac"]["part_number"] == "88650-02680"


@pytest.mark.asyncio
async def test_scan_all_ecus_and_hvac_b1423() -> None:
    async with _mock_mcp_session() as session:
        scan = _parse_tool_json(await session.call_tool("scan_all_ecus_dtcs", {}))
        assert scan["total_dtcs"] == 1

        by_ecu = {e["ecu_key"]: e for e in scan["ecu_results"]}
        assert by_ecu["ecm"]["dtcs"] == []
        assert by_ecu["abs_vsc"]["dtcs"] == []
        assert len(by_ecu["hvac"]["dtcs"]) == 1
        hvac_dtc = by_ecu["hvac"]["dtcs"][0]
        assert hvac_dtc["code"] == "B1423"
        assert hvac_dtc["raw_bytes"] == "94 23"
        assert hvac_dtc["state"] == "confirmed"

        hvac = _parse_tool_json(await session.call_tool("read_hvac_diagnostics", {}))
        assert hvac["dtcs"][0]["code"] == "B1423"
        probes = {p["pid"]: p for p in hvac["mode21_probes"]}
        assert probes["2120"]["status"] == "ok"
        assert probes["2120"]["payload_bytes"] == [0x44, 0x00, 0x00, 0x09]
        assert probes["2101"]["status"] == "negative_response"


@pytest.mark.asyncio
async def test_read_only_guardrails_and_header_restoration() -> None:
    async with _mock_mcp_session() as session:
        ok_res = _parse_tool_json(
            await session.call_tool(
                "send_raw_obd_command",
                {"command": "13", "tx_header": "7C4", "rx_header": "7CC"},
            )
        )
        assert "53 01 94 23" in ok_res["raw_response"]

        # Verify default header was restored by querying 010C without tx_header
        rpm_res = _parse_tool_json(
            await session.call_tool("send_raw_obd_command", {"command": "010C"})
        )
        assert "7E8 04 41 0C 0D 6C" in rpm_res["raw_response"]

        # Verify read-only AT command allowed
        atrv_res = _parse_tool_json(
            await session.call_tool("send_raw_obd_command", {"command": "ATRV"})
        )
        assert atrv_res["raw_response"] == "14.2V"

        # Block destructive / bypass attempts
        for bad_args in (
            {"command": "04"},
            {"command": "14 FF FF FF"},
            {"command": "\u200b04"},
            {"command": "0100\r04"},
            {"command": "ATCAF0"},
            {"command": "10 02"},
            {"command": "010C", "tx_header": "7E0\r04"},
        ):
            blocked = await session.call_tool("send_raw_obd_command", bad_args)
            assert blocked.is_error is True, f"Expected guardrail block for {bad_args}"

        # Block PID injection in read_live_telemetry / read_hvac_diagnostics
        bad_pid = await session.call_tool("read_live_telemetry", {"pids": ["04"]})
        assert bad_pid.is_error is True
        bad_m21 = await session.call_tool("read_hvac_diagnostics", {"mode21_pids": ["04"]})
        assert bad_m21.is_error is True


@pytest.mark.asyncio
async def test_ecu_session_restores_headers_on_exception() -> None:
    transport = MockELM327Transport()
    await transport.connect()
    with pytest.raises(RuntimeError):
        async with transport.ecu_session("7C4", "7CC"):
            raise RuntimeError("boom")
    # Default 7DF header must be restored
    assert "7E8 04 41 0C 0D 6C" in await transport.send_command("010C")
