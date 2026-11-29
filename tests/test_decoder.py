"""Unit tests for ISO-TP CAN framing, 1KR-FE PID decoding, UDS B1423, Mode 09/21, and GATT discovery."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from yaris_obd_mcp.ble_elm327 import discover_gatt_channel
from yaris_obd_mcp.obd_decoder import (
    decode_dtc_bytes,
    decode_mode09_ascii,
    decode_mode09_cvn,
    decode_mode21_response,
    decode_pid_response,
    decode_readiness_0101,
    parse_can_frames,
    parse_obd_dtcs,
    parse_toyota_13_dtcs,
    parse_uds_19_02_dtcs,
)


def test_parse_can_frames_single_and_isotp_multiframe() -> None:
    single = parse_can_frames("7E8 04 41 0C 0D 6C")
    assert single["7E8"] == [bytes([0x41, 0x0C, 0x0D, 0x6C])]

    compact = parse_can_frames("7E804410C0D6C")
    assert compact["7E8"] == [bytes([0x41, 0x0C, 0x0D, 0x6C])]

    raw_0904 = (
        "7E8 10 13 49 04 01 33 30 44\n"
        "7E8 :21 41 34 31 30 30 00 00\n"
        "7E8 :22 00 00 00 00 00 00 00"
    )
    multi = parse_can_frames(raw_0904)
    assert len(multi["7E8"]) == 1
    assert len(multi["7E8"][0]) == 19
    assert multi["7E8"][0][:11] == bytes.fromhex("49 04 01 33 30 44 41 34 31 30 30")


def test_parse_can_frames_sequence_wraparound_and_mismatch() -> None:
    # 16 consecutive frames wrapping 2F -> 20 (total 6 + 16*7 = 118 bytes = 0x76)
    lines = ["7E8 10 76 49 0A 01 41 42 43"]
    for i in range(1, 17):
        seq = i & 0x0F
        lines.append(f"7E8 2{seq:X} 44 45 46 47 48 49 4A")
    parsed = parse_can_frames("\n".join(lines))
    assert len(parsed["7E8"]) == 1
    assert len(parsed["7E8"][0]) == 0x76

    # Dropped frame (21 -> 23) must discard corrupted assembly
    corrupted = parse_can_frames(
        "7E8 10 13 49 04 01 33 30 44\n"
        "7E8 21 41 34 31 30 30 00 00\n"
        "7E8 23 00 00 00 00 00 00 00"
    )
    assert "7E8" not in corrupted


def test_mixed_valid_frame_and_no_data_plus_7f78_pending() -> None:
    # Valid frame followed by NO DATA on bus should keep the valid frame
    reading = decode_pid_response("010C", "7E8 04 41 0C 0D 6C\nNO DATA")
    assert reading.status == "ok"
    assert reading.value == 859.0

    # UDS ResponsePending (7F 21 78) followed by positive response on same ECU
    m21 = decode_mode21_response("2120", "7CC 03 7F 21 78\n7CC 06 61 20 44 00 00 09")
    assert m21.status == "ok"
    assert m21.payload_bytes == [0x44, 0x00, 0x00, 0x09]


@pytest.mark.parametrize(
    ("pid", "raw", "expected_val", "expected_sec", "expected_status"),
    [
        ("0104", "7E8 03 41 04 2D", 17.65, None, "ok"),
        ("0105", "7E8 03 41 05 5F", 55, None, "warming"),
        ("0106", "7E8 03 41 06 86", 4.69, None, "ok"),
        ("0107", "7E8 03 41 07 7F", -0.78, None, "ok"),
        ("010B", "7E8 03 41 0B 1B", 27, None, "ok"),
        ("010C", "7E8 04 41 0C 0D 6C", 859.0, None, "ok"),
        ("010D", "7E8 03 41 0D 00", 0, None, "ok"),
        ("010E", "7E8 03 41 0E A8", 20.0, None, "ok"),
        ("010F", "7E8 03 41 0F 43", 27, None, "ok"),
        ("0111", "7E8 03 41 11 26", 14.9, None, "ok"),
        ("0114", "7E8 04 41 14 7C 86", 0.62, 4.69, "ok"),
        ("0115", "7E8 04 41 15 5A FF", 0.45, None, "ok"),
        ("011F", "7E8 04 41 1F 00 46", 70, None, "ok"),
        ("012C", "7E8 03 41 2C 00", 0.0, None, "ok"),
        ("012E", "7E8 03 41 2E 20", 12.55, None, "ok"),
        ("0130", "7E8 03 41 30 1D", 29, None, "ok"),
        ("0131", "7E8 04 41 31 01 97", 407, None, "ok"),
        ("013C", "7E8 04 41 3C 09 1A", 193.0, None, "ok"),
        ("0142", "7E8 04 41 42 37 46", 14.15, None, "ok"),
        ("0144", "7E8 04 41 44 7F 5C", 14.63, 0.995, "ok"),
    ],
)
def test_decode_verified_1krfe_pids(
    pid: str,
    raw: str,
    expected_val: float | int,
    expected_sec: float | None,
    expected_status: str,
) -> None:
    reading = decode_pid_response(pid, raw)
    assert reading.value == expected_val
    assert reading.secondary_value == expected_sec
    assert reading.status == expected_status


def test_evaluator_boundary_cases() -> None:
    # Low cranking/stalling RPM -> warning
    low_rpm = decode_pid_response("010C", "7E8 04 41 0C 06 40")  # 400 rpm
    assert low_rpm.status == "warning"

    # Smart-charging 13.5 V -> ok, low battery 12.1 V -> warning, overcharge 15.1 V -> warning
    assert decode_pid_response("0142", "7E8 04 41 42 34 BC").status == "ok"  # 13.5 V
    assert decode_pid_response("0142", "7E8 04 41 42 2F 44").status == "warning"  # 12.1 V
    assert decode_pid_response("0142", "7E8 04 41 42 3A FC").status == "warning"  # 15.1 V

    # Open coolant circuit (-40 °C) -> warning
    assert decode_pid_response("0105", "7E8 03 41 05 00").status == "warning"


def test_decode_dtc_prefixes_and_b1423() -> None:
    assert decode_dtc_bytes(0x94, 0x23) == ("B1423", "Body")
    assert decode_dtc_bytes(0x01, 0x71) == ("P0171", "Powertrain")
    assert decode_dtc_bytes(0x52, 0x41) == ("C1241", "Chassis")
    assert decode_dtc_bytes(0xC1, 0x00) == ("U0100", "Network")


def test_decode_uds_19_02_and_toyota_13_b1423() -> None:
    dtcs_19, neg_19 = parse_uds_19_02_dtcs("7CC 07 59 02 FF 94 23 00 08")
    assert neg_19 is None
    assert len(dtcs_19) == 1
    assert dtcs_19[0].code == "B1423"
    assert dtcs_19[0].raw_bytes == "94 23"
    assert dtcs_19[0].state == "confirmed"
    assert dtcs_19[0].status_flags is not None
    assert dtcs_19[0].status_flags.confirmed_dtc is True

    dtcs_pending, _ = parse_uds_19_02_dtcs("7CC 07 59 02 FF 94 23 12 04")
    assert dtcs_pending[0].state == "pending"
    assert dtcs_pending[0].ftb == "12"

    _, nrc = parse_uds_19_02_dtcs("7CC 03 7F 19 11")
    assert nrc is not None and nrc.meaning == "serviceNotSupported"

    dtcs_13, neg_13 = parse_toyota_13_dtcs("7CC 04 53 01 94 23")
    assert neg_13 is None
    assert len(dtcs_13) == 1
    assert dtcs_13[0].code == "B1423"
    assert dtcs_13[0].state == "confirmed"


def test_decode_obd_mode03_dtcs() -> None:
    assert parse_obd_dtcs("7E8 02 43 00", mode="03") == []
    dtcs = parse_obd_dtcs("7E8 04 43 01 01 71", mode="03")
    assert [d.code for d in dtcs] == ["P0171"]


def test_decode_mode09_calid_cvn_ecu_name_and_empty_vin() -> None:
    raw_0904 = (
        "7E8 10 13 49 04 01 33 30 44\n"
        "7E8 21 41 34 31 30 30 00 00\n"
        "7E8 22 00 00 00 00 00 00 00"
    )
    assert decode_mode09_ascii(raw_0904, "0904") == "30DA4100"
    assert decode_mode09_cvn("7E8 07 49 06 01 0F 0D 12 24") == "0F0D1224"

    # Real Yaris 090A response embeds NUL after "ECM" before "-EngineControl"
    raw_090a = (
        "7E8 10 17 49 0A 01 45 43 4D\n"
        "7E8 21 00 2D 45 6E 67 69 6E\n"
        "7E8 22 65 43 6F 6E 74 72 6F\n"
        "7E8 23 6C 00 00 00 00 00 00"
    )
    assert decode_mode09_ascii(raw_090a, "090A") == "ECM-EngineControl"

    # Real Yaris 0902 returns 0xFF filler -> None
    raw_0902 = (
        "7E8 10 14 49 02 01 FF FF FF\n"
        "7E8 21 FF FF FF FF FF FF FF\n"
        "7E8 22 FF FF FF FF FF FF FF"
    )
    assert decode_mode09_ascii(raw_0902, "0902") is None


def test_decode_readiness_and_mode21_fallbacks() -> None:
    readiness = decode_readiness_0101("7E8 06 41 01 00 07 65 00")
    assert readiness.mil_on is False
    assert readiness.emissions_dtc_count == 0
    assert readiness.ignition_type == "spark"
    assert all(m.ready for m in readiness.monitors)

    no_data = decode_mode21_response("213C", "NO DATA")
    assert no_data.status == "no_data"

    nrc = decode_mode21_response("2120", "7CC 03 7F 21 31")
    assert nrc.status == "negative_response"
    assert nrc.negative_response is not None
    assert nrc.negative_response.meaning == "requestOutOfRange"

    mismatch = decode_mode21_response("2120", "7CC 04 61 01 AA BB")
    assert mismatch.status == "error"


def test_dynamic_gatt_discovery_fff0_and_18f0() -> None:
    @dataclass
    class FakeChar:
        uuid: str
        properties: list[str]
        handle: int = 1

    @dataclass
    class FakeService:
        uuid: str
        characteristics: list[FakeChar]

    @dataclass
    class FakeClient:
        services: list[FakeService]

    c1 = FakeClient(
        services=[
            FakeService(
                uuid="00001800-0000-1000-8000-00805f9b34fb",
                characteristics=[FakeChar("00002a00-0000-1000-8000-00805f9b34fb", ["read"], 1)],
            ),
            FakeService(
                uuid="0000fff0-0000-1000-8000-00805f9b34fb",
                characteristics=[
                    FakeChar("0000fff1-0000-1000-8000-00805f9b34fb", ["notify"], 2),
                    FakeChar(
                        "0000fff2-0000-1000-8000-00805f9b34fb",
                        ["write", "write-without-response"],
                        3,
                    ),
                ],
            ),
        ]
    )
    ch1 = discover_gatt_channel(c1)  # type: ignore[arg-type]
    assert ch1.notify_char.uuid.startswith("0000fff1")
    assert ch1.write_char.uuid.startswith("0000fff2")
    assert ch1.write_with_response is False

    c2 = FakeClient(
        services=[
            FakeService(
                uuid="000018f0-0000-1000-8000-00805f9b34fb",
                characteristics=[
                    FakeChar("00002af0-0000-1000-8000-00805f9b34fb", ["notify", "read"], 4),
                    FakeChar("00002af1-0000-1000-8000-00805f9b34fb", ["write"], 5),
                ],
            )
        ]
    )
    ch2 = discover_gatt_channel(c2)  # type: ignore[arg-type]
    assert ch2.notify_char.uuid.startswith("00002af0")
    assert ch2.write_char.uuid.startswith("00002af1")
    assert ch2.write_with_response is True
