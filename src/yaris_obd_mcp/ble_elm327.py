"""macOS CoreBluetooth BLE ELM327 transport using Bleak with dynamic GATT discovery."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from bleak import BleakClient, BleakScanner
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice

from yaris_obd_mcp.models import AdapterStatus, BLEDeviceInfo
from yaris_obd_mcp.transport import (
    AdapterNotConnectedError,
    AdapterNotFoundError,
    ELM327Transport,
    ELMTimeoutError,
    TransportError,
)

logger = logging.getLogger(__name__)

# Known Vgate iCar2 BLE / ELM327 GATT service UUIDs (ordered by preference)
PREFERRED_SERVICE_UUIDS: tuple[str, ...] = (
    "0000fff0-0000-1000-8000-00805f9b34fb",
    "000018f0-0000-1000-8000-00805f9b34fb",
    "0000ffe0-0000-1000-8000-00805f9b34fb",
)

# Known Vgate / ELM327 preferred characteristic UUID pairs (notify, write)
PREFERRED_CHAR_PAIRS: tuple[tuple[str, str], ...] = (
    ("0000fff1-0000-1000-8000-00805f9b34fb", "0000fff2-0000-1000-8000-00805f9b34fb"),
    ("00002af0-0000-1000-8000-00805f9b34fb", "00002af1-0000-1000-8000-00805f9b34fb"),
    ("0000ffe1-0000-1000-8000-00805f9b34fb", "0000ffe1-0000-1000-8000-00805f9b34fb"),
)

# Standard Bluetooth SIG services that are never serial OBD UART channels
IGNORED_STANDARD_SERVICES: set[str] = {
    "00001800-0000-1000-8000-00805f9b34fb",  # Generic Access
    "00001801-0000-1000-8000-00805f9b34fb",  # Generic Attribute
    "0000180a-0000-1000-8000-00805f9b34fb",  # Device Information
    "0000180f-0000-1000-8000-00805f9b34fb",  # Battery Service
}

PROBABLE_NAME_KEYWORDS: tuple[str, ...] = (
    "V-LINK",
    "VLINK",
    "VGATE",
    "ICAR",
    "OBD",
    "ELM327",
    "IOS-VLINK",
)


@dataclass(frozen=True)
class DiscoveredGattChannel:
    """Resolved GATT service and notify/write characteristics."""

    service_uuid: str
    notify_char: BleakGATTCharacteristic
    write_char: BleakGATTCharacteristic
    write_with_response: bool


def _is_probable_obd(name: str, service_uuids: list[str]) -> bool:
    upper_name = name.upper()
    if any(kw in upper_name for kw in PROBABLE_NAME_KEYWORDS):
        return True
    norm_services = {s.lower() for s in service_uuids}
    return any(pref in norm_services for pref in PREFERRED_SERVICE_UUIDS)


def _has_notify(char: BleakGATTCharacteristic) -> bool:
    props = set(char.properties)
    return "notify" in props or "indicate" in props


def _has_write(char: BleakGATTCharacteristic) -> bool:
    props = set(char.properties)
    return "write" in props or "write-without-response" in props


def _char_key(char: BleakGATTCharacteristic) -> object:
    return getattr(char, "handle", None) if getattr(char, "handle", None) is not None else char.uuid.lower()


def discover_gatt_channel(client: BleakClient) -> DiscoveredGattChannel:
    """Dynamically locate a (notify, write) GATT characteristic pair on a connected BLE client."""
    services = list(client.services)

    ordered_services = sorted(
        services,
        key=lambda svc: (
            PREFERRED_SERVICE_UUIDS.index(svc.uuid.lower())
            if svc.uuid.lower() in PREFERRED_SERVICE_UUIDS
            else 999
        ),
    )

    for svc in ordered_services:
        svc_uuid = svc.uuid.lower()
        if svc_uuid in IGNORED_STANDARD_SERVICES:
            continue

        chars = list(svc.characteristics)
        notify_chars = [c for c in chars if _has_notify(c)]
        write_chars = [c for c in chars if _has_write(c)]

        # Check explicit preferred pairs inside this service without overwriting duplicate UUIDs
        for notify_uuid, write_uuid in PREFERRED_CHAR_PAIRS:
            n_char = next((c for c in notify_chars if c.uuid.lower() == notify_uuid), None)
            w_char = next((c for c in write_chars if c.uuid.lower() == write_uuid), None)
            if n_char and w_char:
                use_resp = "write-without-response" not in set(w_char.properties)
                logger.info(
                    "Selected preferred GATT channel svc=%s notify=%s write=%s resp=%s",
                    svc.uuid,
                    n_char.uuid,
                    w_char.uuid,
                    use_resp,
                )
                return DiscoveredGattChannel(
                    service_uuid=svc.uuid,
                    notify_char=n_char,
                    write_char=w_char,
                    write_with_response=use_resp,
                )

        # Generic dynamic match within the service: prefer distinct characteristics
        if notify_chars and write_chars:
            n_char = notify_chars[0]
            distinct_writes = [c for c in write_chars if _char_key(c) != _char_key(n_char)]
            w_char = distinct_writes[0] if distinct_writes else write_chars[0]
            use_resp = "write-without-response" not in set(w_char.properties)
            logger.info(
                "Selected dynamic GATT channel svc=%s notify=%s write=%s resp=%s",
                svc.uuid,
                n_char.uuid,
                w_char.uuid,
                use_resp,
            )
            return DiscoveredGattChannel(
                service_uuid=svc.uuid,
                notify_char=n_char,
                write_char=w_char,
                write_with_response=use_resp,
            )

    raise TransportError(
        "Nessuna coppia di caratteristiche GATT notify + write trovata sul dispositivo BLE."
    )


class BleELM327Transport(ELM327Transport):
    """BLE ELM327 implementation tailored for Vgate iCar2 BLE on macOS CoreBluetooth."""

    def __init__(self, default_device_hint: str | None = None) -> None:
        super().__init__()
        self._default_device_hint = default_device_hint
        self._lifecycle_lock = asyncio.Lock()
        self._client: BleakClient | None = None
        self._channel: DiscoveredGattChannel | None = None
        self._device_name: str | None = None
        self._device_address: str | None = None
        self._elm_version: str | None = None
        self._protocol_desc: str | None = None
        self._rx_buffer = bytearray()
        self._prompt_event = asyncio.Event()
        self._disconnected_unexpectedly = False

    @property
    def is_connected(self) -> bool:
        return bool(
            self._client
            and self._client.is_connected
            and self._channel is not None
            and not self._disconnected_unexpectedly
        )

    def _clear_connection_state(self) -> None:
        self._client = None
        self._channel = None
        self._device_name = None
        self._device_address = None
        self._elm_version = None
        self._protocol_desc = None
        self._rx_buffer.clear()
        self._prompt_event.clear()

    def _on_disconnected(self, _client: BleakClient) -> None:
        logger.warning("BLE adapter disconnected unexpectedly.")
        self._disconnected_unexpectedly = True
        self._clear_connection_state()
        self._prompt_event.set()

    async def scan_devices(self, timeout: float = 5.0) -> list[BLEDeviceInfo]:
        discovered = await BleakScanner.discover(timeout=timeout, return_adv=True)
        results: list[BLEDeviceInfo] = []
        for device, adv in discovered.values():
            name = adv.local_name or device.name or "(Unnamed BLE)"
            uuids = list(adv.service_uuids or [])
            results.append(
                BLEDeviceInfo(
                    name=name,
                    address=str(device.address),
                    rssi=adv.rssi,
                    service_uuids=uuids,
                    is_probable_obd=_is_probable_obd(name, uuids),
                )
            )
        results.sort(key=lambda d: (not d.is_probable_obd, -(d.rssi if d.rssi is not None else -999)))
        return results

    async def _find_target_device(
        self, device_hint: str | None, timeout: float
    ) -> tuple[BLEDevice, str]:
        hint = (device_hint or self._default_device_hint or "").strip()
        discovered = await BleakScanner.discover(timeout=timeout, return_adv=True)

        candidates: list[tuple[int, BLEDevice, str]] = []
        for device, adv in discovered.values():
            name = adv.local_name or device.name or ""
            uuids = list(adv.service_uuids or [])
            addr = str(device.address)
            if hint:
                if hint.lower() == addr.lower() or hint.lower() in name.lower():
                    candidates.append((0, device, name or addr))
                continue
            if _is_probable_obd(name, uuids):
                score = (
                    0
                    if any(k in name.upper() for k in ("V-LINK", "VLINK", "VGATE", "ICAR"))
                    else 1
                )
                candidates.append((score, device, name or addr))

        if not candidates:
            msg = (
                f"Nessun adattatore BLE corrispondente a '{hint}' trovato."
                if hint
                else "Nessun adattatore Vgate/ELM327 BLE trovato. Verifica Bluetooth macOS e chiave quadro ON."
            )
            raise AdapterNotFoundError(msg)

        candidates.sort(key=lambda item: item[0])
        _, best_device, best_name = candidates[0]
        return best_device, best_name

    def _on_notify(self, _sender: BleakGATTCharacteristic, data: bytearray) -> None:
        self._rx_buffer.extend(data)
        if b">" in data or b">" in self._rx_buffer:
            self._prompt_event.set()

    async def connect(self, device_hint: str | None = None, timeout: float = 10.0) -> AdapterStatus:
        async with self._lifecycle_lock:
            if self.is_connected:
                return await self.get_status()

            device, display_name = await self._find_target_device(
                device_hint, timeout=min(timeout, 6.0)
            )
            logger.info("Connecting to BLE OBD adapter %s (%s)", display_name, device.address)

            self._disconnected_unexpectedly = False
            client = BleakClient(
                device,
                disconnected_callback=self._on_disconnected,
                timeout=timeout,
            )
            await client.connect()
            try:
                channel = discover_gatt_channel(client)
                self._rx_buffer.clear()
                self._prompt_event.clear()
                await client.start_notify(channel.notify_char, self._on_notify)

                self._client = client
                self._channel = channel
                self._device_name = display_name
                self._device_address = str(device.address)

                await self._initialize_elm327()
            except Exception:
                try:
                    await client.disconnect()
                except Exception:
                    pass
                self._clear_connection_state()
                raise

        return await self.get_status()

    async def _initialize_elm327(self) -> None:
        """Run standard ELM327 + ISO 15765-4 CAN (ATSP6) initialization."""
        async with self._io_lock:
            atz_resp = await self._send_command_unlocked("ATZ", timeout=5.0)
            self._elm_version = atz_resp.splitlines()[-1].strip() if atz_resp else "ELM327"
            await asyncio.sleep(0.15)
            for cmd in (
                "ATE0",    # Echo off
                "ATL0",    # Linefeeds off
                "ATS1",    # Spaces on for unambiguous CAN frame parsing
                "ATH1",    # CAN headers on (7E8, 7B8, 7CC)
                "ATCAF1",  # CAN Auto Formatting on
                "ATAT1",   # Adaptive timing auto 1
                "ATSP6",   # ISO 15765-4 CAN (11 bit ID, 500 kbaud)
            ):
                resp = await self._send_command_unlocked(cmd, timeout=3.0)
                if "?" in resp:
                    raise TransportError(f"Inizializzazione ELM327 fallita su {cmd}: {resp!r}")
            # Warm up CAN bus search once so subsequent tool calls don't stall on SEARCHING...
            try:
                await self._send_command_unlocked("0100", timeout=5.0)
            except Exception:
                pass
            dp_resp = await self._send_command_unlocked("ATDP", timeout=3.0)
            self._protocol_desc = dp_resp.strip() or "ISO 15765-4 (CAN 11/500)"

    async def disconnect(self) -> None:
        async with self._lifecycle_lock:
            client = self._client
            channel = self._channel
            self._clear_connection_state()
            if client is not None:
                try:
                    if channel is not None and client.is_connected:
                        await client.stop_notify(channel.notify_char)
                except Exception:
                    pass
                try:
                    if client.is_connected:
                        await client.disconnect()
                except Exception:
                    pass

    async def _send_command_unlocked(self, command: str, timeout: float = 3.0) -> str:
        if not self.is_connected or self._client is None or self._channel is None:
            raise AdapterNotConnectedError(
                "Adattatore BLE non connesso. Chiama connect_adapter prima."
            )

        if not command.isascii() or any(ch in command for ch in ("\r", "\n", "\x00")):
            raise ValueError(f"Comando ELM327 non valido (caratteri non consentiti): {command!r}")

        clean_cmd = command.strip()
        if not clean_cmd:
            raise ValueError("Comando ELM327 vuoto non consentito.")

        payload = f"{clean_cmd}\r".encode("ascii")

        self._rx_buffer.clear()
        self._prompt_event.clear()

        # Chunk writes safely for BLE ATT MTU limits
        chunk_size = 20
        for i in range(0, len(payload), chunk_size):
            chunk = payload[i : i + chunk_size]
            await self._client.write_gatt_char(
                self._channel.write_char,
                chunk,
                response=self._channel.write_with_response,
            )

        try:
            await asyncio.wait_for(self._prompt_event.wait(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            partial = self._decode_buffer()
            self._rx_buffer.clear()
            raise ELMTimeoutError(
                f"Timeout ELM327 dopo {timeout}s su comando {clean_cmd!r} (buffer: {partial!r})"
            ) from exc

        if self._disconnected_unexpectedly or not self.is_connected:
            raise AdapterNotConnectedError("Connessione BLE interrotta durante il comando.")

        return self._decode_buffer(echo_cmd=clean_cmd)

    def _decode_buffer(self, echo_cmd: str | None = None) -> str:
        raw = bytes(self._rx_buffer).replace(b"\x00", b"").decode("ascii", errors="ignore")
        raw = raw.replace("\r", "\n")
        if ">" in raw:
            raw = raw.split(">", 1)[0]
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        if echo_cmd and lines and lines[0].upper() == echo_cmd.upper():
            lines = lines[1:]
        return "\n".join(lines)

    async def get_status(self) -> AdapterStatus:
        voltage: str | None = None
        if self.is_connected:
            try:
                voltage = (await self.send_command("ATRV", timeout=2.0)).strip()
            except Exception:
                voltage = None

        return AdapterStatus(
            mode="ble",
            connected=self.is_connected,
            device_name=self._device_name,
            device_address=self._device_address,
            service_uuid=self._channel.service_uuid if self._channel else None,
            notify_char_uuid=self._channel.notify_char.uuid if self._channel else None,
            write_char_uuid=self._channel.write_char.uuid if self._channel else None,
            write_with_response=self._channel.write_with_response if self._channel else None,
            protocol=self._protocol_desc,
            elm_version=self._elm_version,
            adapter_voltage=voltage,
        )
