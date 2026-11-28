"""MCPServer stdio server and CLI live-check runner for Toyota Yaris XP130 (1KR-FE)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Literal

from dotenv import load_dotenv
from mcp.server.mcpserver import Context, MCPServer

from yaris_obd_mcp.diagnostics import (
    collect_ecu_info,
    collect_hvac_diagnostics,
    collect_live_telemetry,
    collect_multi_ecu_dtcs,
    collect_readiness,
)
from yaris_obd_mcp.models import (
    AdapterStatus,
    BLEDeviceInfo,
    ECUInfo,
    HVACDiagnosticsReport,
    MultiECUDiagnosticReport,
    ReadinessReport,
    SessionDetailRecord,
    TelemetrySnapshot,
)
from yaris_obd_mcp.storage import YarisStorage
from yaris_obd_mcp.transport import (
    AdapterNotConnectedError,
    ELM327Transport,
    create_transport,
    validate_can_header,
)

# Strictly route all logging to stderr so stdout remains clean for MCP stdio JSON-RPC.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stderr,
    force=True,
)
logger = logging.getLogger("yaris_obd_mcp")

_READ_ONLY_AT_COMMANDS = frozenset({"ATI", "ATRV", "ATDP", "ATDPN", "AT@1"})
_READ_ONLY_OBD_SERVICES = frozenset({"01", "02", "03", "07", "09", "0A", "13", "19", "21", "22"})
_HEX_CMD_RE = re.compile(r"^[0-9A-F]{2,16}$")
_MODE01_PID_RE = re.compile(r"^01[0-9A-F]{2}$")
_MODE21_PID_RE = re.compile(r"^21[0-9A-F]{2}$")


@dataclass
class AppContext:
    """Shared runtime state injected into MCP tool handlers via lifespan."""

    transport: ELM327Transport
    mode: Literal["ble", "mock"]
    allow_write: bool = False


def _get_app_ctx(ctx: Context) -> AppContext:
    return ctx.request_context.lifespan_context


async def _ensure_connected(transport: ELM327Transport) -> None:
    if not transport.is_connected:
        raise AdapterNotConnectedError(
            "Adattatore non connesso. Chiama 'connect_adapter' prima di leggere la diagnostica."
        )


def _validate_single_line_ascii(value: str, label: str) -> str:
    if not value.isascii() or any(ch in value for ch in ("\r", "\n", "\t", "\x00")):
        raise ValueError(f"{label} contiene caratteri non consentiti: {value!r}")
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{label} non può essere vuoto.")
    return stripped


def _validate_raw_command(command: str, *, allow_write: bool) -> str:
    clean = _validate_single_line_ascii(command, "Comando")
    compact = clean.upper().replace(" ", "")

    if allow_write:
        return clean

    if compact.startswith("AT"):
        if compact not in _READ_ONLY_AT_COMMANDS:
            raise ValueError(
                f"Comando AT {command!r} bloccato in modalità read-only "
                f"(consentiti: {', '.join(sorted(_READ_ONLY_AT_COMMANDS))})."
            )
        return clean

    if not _HEX_CMD_RE.match(compact):
        raise ValueError(f"Comando esadecimale non valido: {command!r}")

    service = compact[:2]
    if service not in _READ_ONLY_OBD_SERVICES:
        raise ValueError(
            f"Servizio OBD/UDS '{service}' in {command!r} bloccato in modalità read-only "
            "(imposta YARIS_OBD_ALLOW_WRITE=1 solo se intendi eseguire cancellazioni/scritture)."
        )
    return clean


def _validate_pid_list(pids: list[str] | None, pattern: re.Pattern[str], label: str) -> list[str] | None:
    if pids is None:
        return None
    validated: list[str] = []
    for pid in pids:
        clean = _validate_single_line_ascii(pid, label).upper().replace(" ", "")
        if not pattern.match(clean):
            raise ValueError(f"{label} non valido: {pid!r} (formato atteso es. '{pattern.pattern}').")
        validated.append(clean)
    return validated


def create_server(
    *,
    mode: Literal["ble", "mock"] | None = None,
    device_hint: str | None = None,
    auto_connect: bool | None = None,
    allow_write: bool | None = None,
) -> MCPServer:
    """Create and configure the yaris-obd-mcp MCPServer instance."""
    resolved_mode: Literal["ble", "mock"] = mode or (
        "mock" if os.getenv("YARIS_OBD_MOCK", "").lower() in ("1", "true", "yes") else "ble"
    )
    resolved_hint = device_hint if device_hint is not None else os.getenv("YARIS_OBD_DEVICE")
    resolved_auto_connect = (
        auto_connect
        if auto_connect is not None
        else (
            resolved_mode == "mock"
            or os.getenv("YARIS_OBD_AUTO_CONNECT", "").lower() in ("1", "true", "yes")
        )
    )
    resolved_allow_write = (
        allow_write
        if allow_write is not None
        else os.getenv("YARIS_OBD_ALLOW_WRITE", "").lower() in ("1", "true", "yes")
    )

    @asynccontextmanager
    async def app_lifespan(_server: MCPServer) -> AsyncIterator[AppContext]:
        transport = create_transport(mode=resolved_mode, device_hint=resolved_hint)
        if resolved_auto_connect:
            try:
                await transport.connect(device_hint=resolved_hint)
                logger.info("Transport (%s) connected during startup.", resolved_mode)
            except Exception as exc:
                logger.warning("Startup auto-connect failed (%s): %s", resolved_mode, exc)
        try:
            yield AppContext(
                transport=transport,
                mode=resolved_mode,
                allow_write=resolved_allow_write,
            )
        finally:
            try:
                await transport.disconnect()
            except Exception as exc:
                logger.warning("Error during transport disconnect on shutdown: %s", exc)
            logger.info("Transport (%s) disconnected on shutdown.", resolved_mode)

    server = MCPServer("yaris-obd-mcp", lifespan=app_lifespan)

    @server.tool()
    async def get_connection_status(ctx: Context) -> AdapterStatus:
        """Restituisce stato connessione BLE/Mock, UUID GATT rilevati, voltaggio e profilo Yaris XP130."""
        app = _get_app_ctx(ctx)
        return await app.transport.get_status()

    @server.tool()
    async def scan_ble_adapters(ctx: Context, timeout_seconds: float = 5.0) -> list[BLEDeviceInfo]:
        """Scansiona i dispositivi BLE su macOS CoreBluetooth evidenziando adattatori Vgate/ELM327."""
        app = _get_app_ctx(ctx)
        return await app.transport.scan_devices(timeout=timeout_seconds)

    @server.tool()
    async def connect_adapter(
        ctx: Context, device_hint: str | None = None, timeout_seconds: float = 10.0
    ) -> AdapterStatus:
        """Connette al Vgate iCar2 BLE (o mock), scopre le caratteristiche notify+write e imposta ATSP6."""
        app = _get_app_ctx(ctx)
        return await app.transport.connect(device_hint=device_hint, timeout=timeout_seconds)

    @server.tool()
    async def disconnect_adapter(ctx: Context) -> dict[str, str | bool]:
        """Disconnette pulitamente l'adattatore OBD BLE."""
        app = _get_app_ctx(ctx)
        await app.transport.disconnect()
        return {"connected": False, "message": "Adattatore disconnesso."}

    @server.tool()
    async def read_live_telemetry(
        ctx: Context,
        group: Literal["all", "engine", "fuel_trim", "electrical", "emissions"] = "all",
        pids: list[str] | None = None,
    ) -> TelemetrySnapshot:
        """Legge i PID verificati dell'ECM 1KR-FE (7E8) e confronta i valori con la baseline sana."""
        app = _get_app_ctx(ctx)
        await _ensure_connected(app.transport)
        clean_pids = _validate_pid_list(pids, _MODE01_PID_RE, "PID Mode 01")
        return await collect_live_telemetry(app.transport, group=group, pids=clean_pids)

    @server.tool()
    async def read_readiness_and_mil(ctx: Context) -> ReadinessReport:
        """Legge Mode 0101 (spia MIL, conteggio DTC emissioni, monitor readiness) + contatori guida."""
        app = _get_app_ctx(ctx)
        await _ensure_connected(app.transport)
        return await collect_readiness(app.transport)

    @server.tool()
    async def read_ecu_info(ctx: Context, include_secondary_ecus: bool = True) -> ECUInfo:
        """Legge Mode 09 su ECM (Calibration ID 0904, CVN 0906, VIN 0902, Nome 090A) e part number ECU secondarie."""
        app = _get_app_ctx(ctx)
        await _ensure_connected(app.transport)
        return await collect_ecu_info(app.transport, include_secondary_ecus=include_secondary_ecus)

    @server.tool()
    async def scan_all_ecus_dtcs(ctx: Context) -> MultiECUDiagnosticReport:
        """Scansiona tutte le centraline mappate: ECM (7E0->7E8), ABS/VSC (7B0->7B8) e Climate/HVAC (7C4->7CC)."""
        app = _get_app_ctx(ctx)
        await _ensure_connected(app.transport)
        return await collect_multi_ecu_dtcs(app.transport)

    @server.tool()
    async def read_hvac_diagnostics(
        ctx: Context, mode21_pids: list[str] | None = None
    ) -> HVACDiagnosticsReport:
        """Diagnostica dedicata Climate/HVAC (7C4->7CC): DTC UDS/Toyota + probing sicuro Mode 21."""
        app = _get_app_ctx(ctx)
        await _ensure_connected(app.transport)
        clean_pids = _validate_pid_list(mode21_pids, _MODE21_PID_RE, "PID Mode 21")
        return await collect_hvac_diagnostics(app.transport, mode21_pids=clean_pids)

    @server.tool()
    async def send_raw_obd_command(
        ctx: Context,
        command: str,
        tx_header: str | None = None,
        rx_header: str | None = None,
    ) -> dict[str, str | None]:
        """Invia un comando AT/OBD/UDS raw in sola lettura (comandi di scrittura/reset bloccati di default)."""
        app = _get_app_ctx(ctx)
        await _ensure_connected(app.transport)

        clean_cmd = _validate_raw_command(command, allow_write=app.allow_write)
        clean_tx = validate_can_header(tx_header) if tx_header is not None else None
        clean_rx = validate_can_header(rx_header) if rx_header is not None else None

        if clean_tx:
            async with app.transport.ecu_session(clean_tx, clean_rx):
                raw = await app.transport.send_command(clean_cmd, timeout=4.0)
        else:
            raw = await app.transport.send_command(clean_cmd, timeout=4.0)

        return {
            "command": clean_cmd,
            "tx_header": clean_tx,
            "rx_header": clean_rx,
            "raw_response": raw,
        }

    @server.tool()
    async def get_latest_synced_session(
        ctx: Context,
        source: Literal["ble", "mock", "any"] = "ble",
    ) -> SessionDetailRecord | dict[str, str | bool]:
        """Legge dal database SQLite l'ultima sessione sincronizzata dall'app iOS YarisOBD."""
        _ = ctx
        load_dotenv()
        storage = YarisStorage()
        if not storage.db_path.exists():
            return {
                "found": False,
                "message": "Nessun database SQLite ancora creato.",
            }
        await storage.init_db_async()
        try:
            filter_src = None if source == "any" else source
            latest = await storage.get_latest_session(source=filter_src)
            if latest is None:
                return {
                    "found": False,
                    "message": "Nessuna sessione sincronizzata trovata nel database SQLite.",
                }
            return latest
        finally:
            storage.close()

    return server


mcp = create_server()


async def _run_cli_check(
    *,
    mode: Literal["ble", "mock"],
    device_hint: str | None,
    scan_only: bool,
) -> None:
    """Run an interactive/one-shot diagnostic report directly from the terminal."""
    transport = create_transport(mode=mode, device_hint=device_hint)
    if scan_only:
        devices = await transport.scan_devices(timeout=6.0)
        print(json.dumps([d.model_dump() for d in devices], indent=2, ensure_ascii=False))
        return

    try:
        status = await transport.connect(device_hint=device_hint, timeout=12.0)
        report: dict[str, object] = {
            "status": status.model_dump(),
            "telemetry": (await collect_live_telemetry(transport)).model_dump(),
            "readiness": (await collect_readiness(transport)).model_dump(),
            "ecu_info": (await collect_ecu_info(transport)).model_dump(),
            "multi_ecu_dtcs": (await collect_multi_ecu_dtcs(transport)).model_dump(),
            "hvac_diagnostics": (await collect_hvac_diagnostics(transport)).model_dump(),
        }
        print(json.dumps(report, indent=2, ensure_ascii=False))
    finally:
        await transport.disconnect()


def main() -> None:
    """CLI entrypoint for yaris-obd-mcp (stdio MCP server or --live-check / --scan-only)."""
    parser = argparse.ArgumentParser(
        prog="yaris-obd-mcp",
        description="MCP server locale macOS per Toyota Yaris XP130 (1KR-FE) via Vgate iCar2 BLE",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Avvia in modalità simulata tarata sui dati reali della Yaris 1KR-FE + B1423",
    )
    parser.add_argument(
        "--device",
        type=str,
        default=None,
        help="Nome parziale o UUID CoreBluetooth del Vgate iCar2 BLE",
    )
    parser.add_argument(
        "--auto-connect",
        action="store_true",
        help="Tenta la connessione BLE automaticamente allo startup",
    )
    cli_mode_group = parser.add_mutually_exclusive_group()
    cli_mode_group.add_argument(
        "--scan-only",
        action="store_true",
        help="Esegue solo una scansione CoreBluetooth e stampa i dispositivi trovati in JSON",
    )
    cli_mode_group.add_argument(
        "--live-check",
        action="store_true",
        help="Esegue un check completo one-shot (connessione + telemetria + DTC + HVAC) su stdout JSON",
    )
    args = parser.parse_args()

    mode: Literal["ble", "mock"] = (
        "mock"
        if (args.mock or os.getenv("YARIS_OBD_MOCK", "").lower() in ("1", "true", "yes"))
        else "ble"
    )
    if args.scan_only or args.live_check:
        asyncio.run(
            _run_cli_check(mode=mode, device_hint=args.device, scan_only=args.scan_only)
        )
        return

    server = create_server(
        mode=mode,
        device_hint=args.device,
        auto_connect=True if args.mock or args.auto_connect else None,
    )
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
