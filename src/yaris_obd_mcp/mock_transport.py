"""Realistic ELM327 + CAN 11-bit simulator calibrated on the user's Yaris XP130 1KR-FE."""

from __future__ import annotations

import random

from yaris_obd_mcp.models import AdapterStatus, BLEDeviceInfo
from yaris_obd_mcp.transport import AdapterNotConnectedError, ELM327Transport

# Exact verified PID payloads for Toyota Yaris XP130 1KR-FE baseline (129,688 km)
_ECM_PID_BYTES: dict[str, list[int]] = {
    "0100": [0x41, 0x00, 0xBE, 0x3E, 0xB8, 0x13],  # Supported PIDs 01-20
    "0120": [0x41, 0x20, 0x80, 0x03, 0x80, 0x01],  # Supported PIDs 21-40 (incl. 0130, 0131, 013C)
    "0140": [0x41, 0x40, 0x48, 0x00, 0x00, 0x00],  # Supported PIDs 41-60 (incl. 0142, 0144)
    "0101": [0x41, 0x01, 0x00, 0x07, 0x65, 0x00],  # MIL OFF, 0 DTC, spark monitors ready
    "0104": [0x41, 0x04, 0x2D],                    # 17.65 %
    "0105": [0x41, 0x05, 0x5F],                    # 55 °C
    "0106": [0x41, 0x06, 0x86],                    # +4.69 %
    "0107": [0x41, 0x07, 0x7F],                    # -0.78 %
    "010B": [0x41, 0x0B, 0x1B],                    # 27 kPa
    "010C": [0x41, 0x0C, 0x0D, 0x6C],              # 859 rpm
    "010D": [0x41, 0x0D, 0x00],                    # 0 km/h
    "010E": [0x41, 0x0E, 0xA8],                    # +20.0 °
    "010F": [0x41, 0x0F, 0x43],                    # 27 °C
    "0111": [0x41, 0x11, 0x26],                    # 14.9 %
    "0114": [0x41, 0x14, 0x7C, 0x86],              # 0.62 V, +4.69%
    "0115": [0x41, 0x15, 0x5A, 0xFF],              # 0.45 V
    "011F": [0x41, 0x1F, 0x00, 0x46],              # 70 s
    "012C": [0x41, 0x2C, 0x00],                    # 0.0 % EGR
    "012E": [0x41, 0x2E, 0x00],                    # 0.0 % EVAP
    "0130": [0x41, 0x30, 0x1D],                    # 29
    "0131": [0x41, 0x31, 0x01, 0x97],              # 407 km
    "013C": [0x41, 0x3C, 0x09, 0x1A],              # 193.0 °C
    "0142": [0x41, 0x42, 0x37, 0x46],              # 14.15 V
    "0144": [0x41, 0x44, 0x7F, 0x5C],              # 14.63 AFR (lambda 0.995)
}


class MockELM327Transport(ELM327Transport):
    """In-memory ELM327 + CAN bus simulator matching the real Yaris XP130 responses."""

    def __init__(self, deterministic: bool = True) -> None:
        super().__init__()
        self._deterministic = deterministic
        self._connected = False
        self._tx_header = "7DF"
        self._rx_filter: str | None = None
        self._headers = True
        self._spaces = True
        self._protocol = "ATSP6"

    @property
    def is_connected(self) -> bool:
        return self._connected

    async def scan_devices(self, timeout: float = 5.0) -> list[BLEDeviceInfo]:
        return [
            BLEDeviceInfo(
                name="IOS-Vlink (Mock Vgate iCar2 BLE)",
                address="00000000-MOCK-VGATE-ICAR2-YARIS1KRFE",
                rssi=-41,
                service_uuids=["000018f0-0000-1000-8000-00805f9b34fb"],
                is_probable_obd=True,
            )
        ]

    async def connect(self, device_hint: str | None = None, timeout: float = 10.0) -> AdapterStatus:
        self._connected = True
        self._tx_header = "7DF"
        self._rx_filter = None
        return await self.get_status()

    async def disconnect(self) -> None:
        self._connected = False

    def _filter_reply(self, can_id: str, reply: str) -> str:
        if self._rx_filter and can_id != self._rx_filter:
            return "NO DATA"
        return reply

    def _format_single_frame(self, can_id: str, payload: list[int]) -> str:
        frame = [len(payload)] + payload
        hex_bytes = [f"{b:02X}" for b in frame]
        sep = " " if self._spaces else ""
        if self._headers:
            return self._filter_reply(can_id, f"{can_id}{sep}{sep.join(hex_bytes)}")
        return self._filter_reply(can_id, sep.join(f"{b:02X}" for b in payload))

    def _format_multi_frame(self, can_id: str, payload: list[int]) -> str:
        sep = " " if self._spaces else ""
        if not self._headers:
            return self._filter_reply(can_id, f"0:{sep}{sep.join(f'{b:02X}' for b in payload)}")

        total_len = len(payload)
        ff_pci = [0x10 | ((total_len >> 8) & 0x0F), total_len & 0xFF]
        ff_data = payload[:6]
        lines = [ff_pci + ff_data]

        idx = 6
        seq = 1
        while idx < total_len:
            chunk = payload[idx : idx + 7]
            while len(chunk) < 7:
                chunk.append(0x00)
            lines.append([0x20 | (seq & 0x0F)] + chunk)
            idx += 7
            seq = (seq + 1) & 0x0F

        out: list[str] = [f"{can_id}{sep}{sep.join(f'{b:02X}' for b in ln)}" for ln in lines]
        return self._filter_reply(can_id, "\n".join(out))

    async def _send_command_unlocked(self, command: str, timeout: float = 3.0) -> str:
        if not self._connected:
            raise AdapterNotConnectedError("Mock transport non connesso.")

        if not command.isascii() or any(ch in command for ch in ("\r", "\n", "\x00")):
            raise ValueError(f"Comando non valido: {command!r}")

        cmd = command.strip().upper().replace(" ", "")
        if not cmd:
            raise ValueError("Comando vuoto non consentito.")

        if cmd == "ATZ":
            return "ELM327 v2.2"
        if cmd in ("ATE0", "ATL0", "ATCAF1", "ATAT1", "ATSP6", "ATAR"):
            return "OK"
        if cmd == "ATS1":
            self._spaces = True
            return "OK"
        if cmd == "ATS0":
            self._spaces = False
            return "OK"
        if cmd == "ATH1":
            self._headers = True
            return "OK"
        if cmd == "ATH0":
            self._headers = False
            return "OK"
        if cmd == "ATDP":
            return "ISO 15765-4 (CAN 11/500)"
        if cmd == "ATDPN":
            return "A6"
        if cmd == "ATRV":
            return "14.2V"
        if cmd.startswith("ATSH"):
            self._tx_header = cmd[4:] or "7DF"
            return "OK"
        if cmd in ("ATCRA", "ATCR"):
            self._rx_filter = None
            return "OK"
        if cmd.startswith("ATCRA"):
            self._rx_filter = cmd[5:]
            return "OK"
        if cmd.startswith("AT"):
            return "OK"

        if self._tx_header in ("7DF", "7E0"):
            return self._handle_ecm_command(cmd)
        if self._tx_header == "7B0":
            return self._handle_abs_command(cmd)
        if self._tx_header == "7C4":
            return self._handle_hvac_command(cmd)

        return "NO DATA"

    def _handle_ecm_command(self, cmd: str) -> str:
        if cmd in _ECM_PID_BYTES:
            payload = list(_ECM_PID_BYTES[cmd])
            if not self._deterministic and cmd == "010C":
                rpm_raw = 3436 + random.randint(-8, 8)
                payload[2] = (rpm_raw >> 8) & 0xFF
                payload[3] = rpm_raw & 0xFF
            return self._format_single_frame("7E8", payload)

        if cmd == "03":
            return self._format_single_frame("7E8", [0x43, 0x00])
        if cmd == "07":
            return self._format_single_frame("7E8", [0x47, 0x00])
        if cmd == "0A":
            return "NO DATA"
        if cmd.startswith("0202"):
            return self._format_single_frame("7E8", [0x42, 0x02, 0x00, 0x00, 0x00])
        if cmd.startswith("02"):
            return "NO DATA"
        if cmd.startswith("1902"):
            return self._format_single_frame("7E8", [0x7F, 0x19, 0x11])

        if cmd == "0904":
            calid = b"30DA4100".ljust(16, b"\x00")
            return self._format_multi_frame("7E8", [0x49, 0x04, 0x01] + list(calid))
        if cmd == "0906":
            return self._format_single_frame("7E8", [0x49, 0x06, 0x01, 0x0F, 0x0D, 0x12, 0x24])
        if cmd == "090A":
            ecu_name = b"ECM\x00-EngineControl".ljust(20, b"\x00")
            return self._format_multi_frame("7E8", [0x49, 0x0A, 0x01] + list(ecu_name))
        if cmd == "0902":
            return self._format_multi_frame("7E8", [0x49, 0x02, 0x01] + [0xFF] * 17)

        return "NO DATA"

    def _handle_abs_command(self, cmd: str) -> str:
        if cmd.startswith("1902"):
            return self._format_single_frame("7B8", [0x7F, 0x19, 0x11])
        if cmd == "13":
            return self._format_single_frame("7B8", [0x53, 0x00])
        if cmd == "22F187":
            part = list(b"89541-0D170")
            return self._format_multi_frame("7B8", [0x62, 0xF1, 0x87] + part)
        return "NO DATA"

    def _handle_hvac_command(self, cmd: str) -> str:
        # Matches real Yaris 2012 7C4->7CC behavior: UDS 19 02 -> 7F 19 11, Service 13 -> B1423
        if cmd.startswith("1902"):
            return self._format_single_frame("7CC", [0x7F, 0x19, 0x11])
        if cmd == "13":
            return self._format_single_frame("7CC", [0x53, 0x01, 0x94, 0x23])
        if cmd == "22F187":
            part = list(b"88650-02680")
            return self._format_multi_frame("7CC", [0x62, 0xF1, 0x87] + part)
        if cmd == "2120":
            return self._format_single_frame("7CC", [0x61, 0x20, 0x44, 0x00, 0x00, 0x09])
        if cmd.startswith("21"):
            return self._format_single_frame("7CC", [0x7F, 0x21, 0x12])
        return "NO DATA"

    async def get_status(self) -> AdapterStatus:
        return AdapterStatus(
            mode="mock",
            connected=self._connected,
            device_name="IOS-Vlink (Mock Vgate iCar2 BLE)",
            device_address="00000000-MOCK-VGATE-ICAR2-YARIS1KRFE",
            service_uuid="000018f0-0000-1000-8000-00805f9b34fb",
            notify_char_uuid="00002af0-0000-1000-8000-00805f9b34fb",
            write_char_uuid="00002af1-0000-1000-8000-00805f9b34fb",
            write_with_response=False,
            protocol="ISO 15765-4 (CAN 11/500)",
            elm_version="ELM327 v2.2",
            adapter_voltage="14.2V" if self._connected else None,
        )
