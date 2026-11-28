"""Abstract ELM327 transport interface and transport factory (live BLE vs mock)."""

from __future__ import annotations

import asyncio
import re
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from yaris_obd_mcp.models import AdapterStatus, BLEDeviceInfo

_CAN_HEADER_RE = re.compile(r"^(?:[0-9A-F]{3}|[0-9A-F]{8})$")


class TransportError(RuntimeError):
    """Base error for ELM327 transport failures."""


class AdapterNotFoundError(TransportError):
    """Raised when no compatible BLE OBD adapter can be discovered."""


class AdapterNotConnectedError(TransportError):
    """Raised when an operation requires an active adapter connection."""


class ELMTimeoutError(TransportError):
    """Raised when the ELM327 adapter does not return a '>' prompt in time."""


class ECUHeaderError(TransportError):
    """Raised when switching CAN TX/RX headers fails."""


def validate_can_header(header: str) -> str:
    """Validate an 11-bit (3 hex) or 29-bit (8 hex) CAN identifier."""
    norm = header.strip().upper()
    if not norm.isascii() or not _CAN_HEADER_RE.match(norm):
        raise ECUHeaderError(
            f"Header CAN non valido: {header!r} (atteso esadecimale 3 o 8 caratteri, es. '7E0')."
        )
    return norm


class ELM327Transport(ABC):
    """Async transport abstraction over an ELM327-compatible adapter."""

    def __init__(self) -> None:
        self._io_lock = asyncio.Lock()
        self._session_lock = asyncio.Lock()

    @property
    @abstractmethod
    def is_connected(self) -> bool:
        """Return True if the transport is connected and initialized."""

    @abstractmethod
    async def scan_devices(self, timeout: float = 5.0) -> list[BLEDeviceInfo]:
        """Scan for available adapters."""

    @abstractmethod
    async def connect(self, device_hint: str | None = None, timeout: float = 10.0) -> AdapterStatus:
        """Connect to the adapter, discover channels, and initialize ISO 15765-4 CAN."""

    @abstractmethod
    async def disconnect(self) -> None:
        """Close the adapter connection cleanly."""

    @abstractmethod
    async def _send_command_unlocked(self, command: str, timeout: float = 3.0) -> str:
        """Send a single ELM327 command without acquiring the outer lock."""

    async def send_command(self, command: str, timeout: float = 3.0) -> str:
        """Serialize and execute a single ELM327 AT/OBD/UDS command."""
        async with self._io_lock:
            return await self._send_command_unlocked(command, timeout=timeout)

    async def set_headers(self, tx_header: str, rx_header: str | None = None) -> None:
        """Set ELM327 CAN TX header (ATSH) and optional RX filter (ATCRA)."""
        tx = validate_can_header(tx_header)
        rx = validate_can_header(rx_header) if rx_header else None
        async with self._io_lock:
            resp = await self._send_command_unlocked(f"ATSH {tx}")
            if "OK" not in resp.upper():
                raise ECUHeaderError(f"Impossibile impostare ATSH {tx}: {resp!r}")
            if rx is not None:
                rx_resp = await self._send_command_unlocked(f"ATCRA {rx}")
                if "OK" not in rx_resp.upper():
                    try:
                        await self._send_command_unlocked("ATSH 7DF")
                    except Exception:
                        pass
                    raise ECUHeaderError(f"Impossibile impostare ATCRA {rx}: {rx_resp!r}")

    async def reset_headers(self) -> None:
        """Restore default OBD-II CAN headers (ATSH 7DF and clear ATCRA filter)."""
        async with self._io_lock:
            await self._send_command_unlocked("ATSH 7DF")
            await self._send_command_unlocked("ATCRA")

    @asynccontextmanager
    async def ecu_session(
        self, tx_header: str, rx_header: str | None = None
    ) -> AsyncIterator[None]:
        """Serialize multi-command ECU sessions so concurrent calls never clobber CAN headers."""
        async with self._session_lock:
            try:
                await self.set_headers(tx_header, rx_header)
                yield
            finally:
                try:
                    await self.reset_headers()
                except Exception:
                    # Never mask the original diagnostic error during cleanup
                    pass

    @abstractmethod
    async def get_status(self) -> AdapterStatus:
        """Return live adapter status, GATT metadata, and protocol details."""


def create_transport(
    mode: Literal["ble", "mock"] = "ble",
    device_hint: str | None = None,
    *,
    deterministic_mock: bool = True,
) -> ELM327Transport:
    """Create the requested ELM327 transport instance."""
    if mode == "mock":
        from yaris_obd_mcp.mock_transport import MockELM327Transport

        return MockELM327Transport(deterministic=deterministic_mock)

    from yaris_obd_mcp.ble_elm327 import BleELM327Transport

    return BleELM327Transport(default_device_hint=device_hint)
