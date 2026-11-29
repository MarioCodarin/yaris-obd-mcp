"""Pure OBD-II, ISO-TP (ISO 15765-4 CAN 11-bit), UDS (ISO 14229), and Toyota decoder."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

from yaris_obd_mcp.models import (
    DTCStatusFlags,
    DiagnosticTroubleCode,
    HealthyRange,
    Mode21ProbeItem,
    NegativeResponse,
    ReadinessMonitor,
    ReadinessReport,
    TelemetryReading,
)

ELM_ERROR_TOKENS = (
    "NO DATA",
    "STOPPED",
    "CAN ERROR",
    "BUS INIT: ...ERROR",
    "UNABLE TO CONNECT",
    "BUFFER FULL",
    "<DATA ERROR",
    "DATA ERROR",
    "LV RESET",
    "ERROR",
    "?",
)

UDS_NRC_MEANINGS: dict[int, str] = {
    0x10: "generalReject",
    0x11: "serviceNotSupported",
    0x12: "subFunctionNotSupported",
    0x13: "incorrectMessageLengthOrInvalidFormat",
    0x21: "busyRepeatRequest",
    0x22: "conditionsNotCorrect",
    0x24: "requestSequenceError",
    0x31: "requestOutOfRange",
    0x33: "securityAccessDenied",
    0x72: "generalProgrammingFailure",
    0x78: "requestCorrectlyReceived-ResponsePending",
    0x7E: "subFunctionNotSupportedInActiveSession",
    0x7F: "serviceNotSupportedInActiveSession",
}

KNOWN_DTC_DESCRIPTIONS: dict[str, str] = {
    "B1423": "Open in Pressure Sensor Circuit / Abnormal Refrigerant Pressure (A/C Amplifier)",
    "B1421": "Solar Sensor Circuit (Passenger Side)",
    "B1424": "Solar Sensor Circuit (Driver Side)",
    "B1411": "Room Temperature Sensor Circuit",
    "B1412": "Ambient Temperature Sensor Circuit",
    "B1413": "Evaporator Temperature Sensor Circuit",
    "P0171": "System Too Lean (Bank 1)",
    "P0172": "System Too Rich (Bank 1)",
    "P0300": "Random/Multiple Cylinder Misfire Detected",
    "P0301": "Cylinder 1 Misfire Detected",
    "P0302": "Cylinder 2 Misfire Detected",
    "P0303": "Cylinder 3 Misfire Detected",
    "P0420": "Catalyst System Efficiency Below Threshold (Bank 1)",
    "C1241": "Low or High Power Supply Voltage (ABS/VSC)",
}

_HEX_RE = re.compile(r"^[0-9A-Fa-f]+$")
_CAN_ID_RE = re.compile(r"^[0-9A-Fa-f]{3}$")
_CAF1_LINE_PREFIX_RE = re.compile(r"^[0-9A-Fa-f]{1,2}:$")


def is_no_data_or_error(raw: str) -> str | None:
    """Return matched ELM327 error/no-data token if present, otherwise None."""
    upper = raw.strip().upper()
    if not upper:
        return "NO DATA"
    for token in ELM_ERROR_TOKENS:
        if token == "?":
            if upper == "?" or "\n?" in upper:
                return "?"
        elif token in upper:
            return token
    return None


def extract_ascii_text(raw_bytes: bytes | bytearray | list[int]) -> str:
    """Extract printable ASCII characters (0x20..0x7E), stripping embedded NUL/control bytes."""
    return bytes(b for b in raw_bytes if 0x20 <= b <= 0x7E).decode("ascii", errors="ignore").strip()


def _tokenize_hex_bytes(tokens: list[str]) -> list[int]:
    """Convert space-separated hex tokens (or concatenated hex string) into byte ints."""
    out: list[int] = []
    for tok in tokens:
        clean = tok.strip().lstrip(":")
        if not clean or not _HEX_RE.match(clean):
            continue
        if len(clean) == 2:
            out.append(int(clean, 16))
        elif len(clean) % 2 == 0:
            for i in range(0, len(clean), 2):
                out.append(int(clean[i : i + 2], 16))
    return out


def parse_can_frames(raw: str) -> dict[str, list[bytes]]:
    """Parse ELM327 CAN 11-bit output (ATH1 + ATCAF1/ATCAF0 or headerless) per ECU RX ID.

    Supports:
    - Single frame with header: ``7E8 04 41 0C 0D 6C``
    - Multi-frame ISO-TP with header: ``7E8 10 14 49 04 ...`` + ``7E8 21 ...`` or ``7E8 :21 ...``
    - Sequence wraparound (``2F -> 20``) with sequence-number validation
    - Compact (ATS0) with header: ``7E804410C0D6C``
    - Headerless ATCAF1 lines: ``0: 49 04 ...`` / ``1: ...`` or plain ``41 0C 0D 6C``
    """
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    grouped_raw_lines: dict[str, list[list[int]]] = {}
    headerless_msgs: list[bytes] = []
    headerless_caf1_buf = bytearray()

    for line in lines:
        upper = line.upper()
        if upper.startswith(("SEARCHING", "BUS INIT", "FC:", "AT", ">")):
            continue
        if is_no_data_or_error(upper) is not None:
            continue

        parts = line.split()
        # Handle headerless CAF1 numbered lines like "0: 49 04 ..."
        if _CAF1_LINE_PREFIX_RE.match(parts[0]):
            idx = int(parts[0][:-1], 16)
            if idx == 0 and headerless_caf1_buf:
                headerless_msgs.append(bytes(headerless_caf1_buf))
                headerless_caf1_buf.clear()
            headerless_caf1_buf.extend(_tokenize_hex_bytes(parts[1:]))
            continue

        # Handle compact ATS0 line starting with 3-hex-char CAN ID (e.g. 7E804410C0D6C)
        if len(parts) == 1 and len(parts[0]) >= 5 and _HEX_RE.match(parts[0]):
            candidate_id = parts[0][:3].upper()
            rest = parts[0][3:]
            if candidate_id.startswith("7") and len(rest) % 2 == 0:
                grouped_raw_lines.setdefault(candidate_id, []).append(
                    _tokenize_hex_bytes([rest])
                )
                continue

        # Handle standard space-separated CAN line with 11-bit ID (e.g. 7E8 04 41 0C 0D 6C or 7E8: ...)
        first_id = parts[0].rstrip(":")
        if len(parts) >= 2 and _CAN_ID_RE.match(first_id):
            can_id = first_id.upper()
            frame_bytes = _tokenize_hex_bytes(parts[1:])
            if frame_bytes:
                grouped_raw_lines.setdefault(can_id, []).append(frame_bytes)
            continue

        # Fallback: plain hex payload without CAN ID
        parsed = _tokenize_hex_bytes(parts)
        if parsed:
            headerless_msgs.append(bytes(parsed))

    if headerless_caf1_buf:
        headerless_msgs.append(bytes(headerless_caf1_buf))

    messages_by_ecu: dict[str, list[bytes]] = {}

    for can_id, frames in grouped_raw_lines.items():
        ecu_msgs: list[bytes] = []
        active_buf: bytearray | None = None
        expected_len: int | None = None
        expected_seq = 1

        for frame in frames:
            pci = frame[0]
            frame_type = (pci & 0xF0) >> 4

            if frame_type == 0:
                # ISO-TP Single Frame: discard any incomplete multi-frame assembly
                active_buf = None
                expected_len = None
                sf_len = pci & 0x0F
                if sf_len == 0:
                    ecu_msgs.append(bytes(frame))
                else:
                    ecu_msgs.append(bytes(frame[1 : 1 + sf_len]))

            elif frame_type == 1 and len(frame) >= 2:
                # ISO-TP First Frame: 12-bit length = ((pci & 0x0F) << 8) | frame[1]
                expected_len = ((pci & 0x0F) << 8) | frame[1]
                active_buf = bytearray(frame[2:])
                expected_seq = 1
                if expected_len <= len(active_buf):
                    ecu_msgs.append(bytes(active_buf[:expected_len]))
                    active_buf = None
                    expected_len = None

            elif frame_type == 2:
                # ISO-TP Consecutive Frame: validate 4-bit sequence number (1..F, 0, 1..)
                if active_buf is not None:
                    seq = pci & 0x0F
                    if seq != expected_seq:
                        # Sequence mismatch (dropped or out-of-order frame): discard corrupted assembly
                        active_buf = None
                        expected_len = None
                        continue
                    active_buf.extend(frame[1:])
                    expected_seq = (expected_seq + 1) & 0x0F
                    if expected_len is not None and len(active_buf) >= expected_len:
                        ecu_msgs.append(bytes(active_buf[:expected_len]))
                        active_buf = None
                        expected_len = None

            elif frame_type == 3:
                # Flow Control frame — ignore
                continue
            else:
                ecu_msgs.append(bytes(frame))

        if ecu_msgs:
            messages_by_ecu[can_id] = ecu_msgs

    if headerless_msgs:
        messages_by_ecu.setdefault("UNKNOWN", []).extend(headerless_msgs)

    return messages_by_ecu


def extract_negative_response(payload: bytes) -> NegativeResponse | None:
    """Return NegativeResponse if payload is a UDS 0x7F negative response."""
    if len(payload) >= 3 and payload[0] == 0x7F:
        svc = payload[1]
        nrc = payload[2]
        return NegativeResponse(
            service_id=f"0x{svc:02X}",
            nrc=f"0x{nrc:02X}",
            meaning=UDS_NRC_MEANINGS.get(nrc, "unknownNegativeResponseCode"),
        )
    return None


def first_payload_for_service(
    raw: str,
    expected_positive_sid: int,
    preferred_ecu: str | None = None,
    expected_subfunction: int | None = None,
) -> tuple[str, bytes | None, NegativeResponse | None]:
    """Extract the first matching service response payload and ECU ID from raw ELM327 text."""
    frames_by_ecu = parse_can_frames(raw)
    ordered_ecus = list(frames_by_ecu.keys())
    if preferred_ecu and preferred_ecu.upper() in frames_by_ecu:
        key = preferred_ecu.upper()
        ordered_ecus = [key] + [k for k in ordered_ecus if k != key]

    first_neg: tuple[str, NegativeResponse] | None = None
    for ecu in ordered_ecus:
        for payload in frames_by_ecu[ecu]:
            if payload and payload[0] == expected_positive_sid:
                if expected_subfunction is not None and (
                    len(payload) < 2 or payload[1] != expected_subfunction
                ):
                    continue
                return ecu, payload, None
            neg = extract_negative_response(payload)
            if neg is not None and first_neg is None:
                first_neg = (ecu, neg)

    if first_neg is not None:
        return first_neg[0], None, first_neg[1]
    return preferred_ecu or "UNKNOWN", None, None


# ---------------------------------------------------------------------------
# Mode 01 / 02 PID Decoding for Toyota Yaris 1.0 1KR-FE
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PIDSpec:
    pid: str
    name: str
    unit: str
    data_bytes: int
    decoder: Callable[[list[int]], tuple[float | int, float | None, str | None]]
    healthy_range: HealthyRange | None = None
    status_evaluator: Callable[[float | int], tuple[str, str | None]] | None = None


def _decode_narrowband_o2(b: list[int]) -> tuple[float, float | None, str | None]:
    voltage = round(b[0] / 200.0, 2)
    if b[1] == 0xFF:
        return voltage, None, None
    return voltage, round((b[1] - 128) * 100.0 / 128.0, 2), "%"


def _eval_coolant(temp: float | int) -> tuple[str, str | None]:
    if temp <= -35:
        return "warning", f"Lettura anomala sensore refrigerante ({temp} °C: possibile circuito aperto)"
    if temp < 80:
        return "warming", "Motore in riscaldamento / freddo (a regime sano: 85–95 °C)"
    if temp <= 102:
        return "ok", None
    return "warning", f"Temperatura refrigerante elevata ({temp} °C > 102 °C)"


def _eval_fuel_trim(val: float | int) -> tuple[str, str | None]:
    if -10.0 <= float(val) <= 10.0:
        return "ok", None
    return "warning", f"Fuel trim fuori range sano (-10% .. +10%): {val}%"


def _eval_rpm(rpm: float | int) -> tuple[str, str | None]:
    frpm = float(rpm)
    if frpm == 0:
        return "warming", "Motore spento (quadro ON)"
    if frpm < 600:
        return "warning", f"Regime troppo basso ({rpm} rpm < 600 rpm: avviamento o minimo instabile)"
    if frpm <= 950:
        return "ok", None
    return "ok", "Regime sopra il minimo (fast-idle a freddo o sotto carico)"


def _eval_voltage(v: float | int) -> tuple[str, str | None]:
    fv = float(v)
    if 13.7 <= fv <= 14.6:
        return "ok", "Alternatore in carica regolare (motore acceso)"
    if 13.0 <= fv < 13.7:
        return "ok", "Carica ridotta / smart-charging o tensione residua post-marcia"
    if 12.2 <= fv < 13.0:
        return "ok", "Batteria regolare a motore spento / quadro ON (12.3–12.6 V)"
    if fv < 12.2:
        return "warning", f"Tensione bassa ({fv} V): verificare stato batteria o alternatore"
    if fv <= 14.8:
        return "ok", f"Carica elevata a freddo ({fv} V)"
    return "warning", f"Sovratensione impianto ({fv} V > 14.8 V): verificare regolatore alternatore"


PID_SPECS: dict[str, PIDSpec] = {
    "0104": PIDSpec(
        pid="0104",
        name="Calculated Engine Load",
        unit="%",
        data_bytes=1,
        decoder=lambda b: (round(b[0] * 100.0 / 255.0, 2), None, None),
        healthy_range=HealthyRange(min_value=10.0, max_value=30.0, description="Minimo tipico ~15–25 %"),
    ),
    "0105": PIDSpec(
        pid="0105",
        name="Engine Coolant Temperature",
        unit="°C",
        data_bytes=1,
        decoder=lambda b: (b[0] - 40, None, None),
        healthy_range=HealthyRange(min_value=80.0, max_value=102.0, description="A regime sano: 85–95 °C"),
        status_evaluator=_eval_coolant,
    ),
    "0106": PIDSpec(
        pid="0106",
        name="Short Term Fuel Trim (STFT Bank 1)",
        unit="%",
        data_bytes=1,
        decoder=lambda b: (round((b[0] - 128) * 100.0 / 128.0, 2), None, None),
        healthy_range=HealthyRange(min_value=-10.0, max_value=10.0, description="Range sano: -10% .. +10%"),
        status_evaluator=_eval_fuel_trim,
    ),
    "0107": PIDSpec(
        pid="0107",
        name="Long Term Fuel Trim (LTFT Bank 1)",
        unit="%",
        data_bytes=1,
        decoder=lambda b: (round((b[0] - 128) * 100.0 / 128.0, 2), None, None),
        healthy_range=HealthyRange(min_value=-10.0, max_value=10.0, description="Range sano: -10% .. +10%"),
        status_evaluator=_eval_fuel_trim,
    ),
    "010B": PIDSpec(
        pid="010B",
        name="Intake Manifold Absolute Pressure (MAP)",
        unit="kPa",
        data_bytes=1,
        decoder=lambda b: (b[0], None, None),
        healthy_range=HealthyRange(min_value=22.0, max_value=40.0, description="Minimo 1KR-FE ~24–35 kPa (sensore MAP)"),
    ),
    "010C": PIDSpec(
        pid="010C",
        name="Engine RPM",
        unit="rpm",
        data_bytes=2,
        decoder=lambda b: (round(((b[0] * 256) + b[1]) / 4.0, 1), None, None),
        healthy_range=HealthyRange(min_value=600.0, max_value=950.0, description="Minimo a caldo sano: 650–850 rpm"),
        status_evaluator=_eval_rpm,
    ),
    "010D": PIDSpec(
        pid="010D",
        name="Vehicle Speed",
        unit="km/h",
        data_bytes=1,
        decoder=lambda b: (b[0], None, None),
    ),
    "010E": PIDSpec(
        pid="010E",
        name="Timing Advance",
        unit="°",
        data_bytes=1,
        decoder=lambda b: (round((b[0] / 2.0) - 64.0, 1), None, None),
    ),
    "010F": PIDSpec(
        pid="010F",
        name="Intake Air Temperature (IAT)",
        unit="°C",
        data_bytes=1,
        decoder=lambda b: (b[0] - 40, None, None),
    ),
    "0111": PIDSpec(
        pid="0111",
        name="Throttle Position",
        unit="%",
        data_bytes=1,
        decoder=lambda b: (round(b[0] * 100.0 / 255.0, 2), None, None),
    ),
    "0114": PIDSpec(
        pid="0114",
        name="O2 Sensor B1S1",
        unit="V",
        data_bytes=2,
        decoder=_decode_narrowband_o2,
        healthy_range=HealthyRange(min_value=0.1, max_value=0.9, description="Oscillazione narrowband 0.1–0.9 V"),
    ),
    "0115": PIDSpec(
        pid="0115",
        name="O2 Sensor B1S2",
        unit="V",
        data_bytes=2,
        decoder=_decode_narrowband_o2,
        healthy_range=HealthyRange(min_value=0.35, max_value=0.75, description="Post-cat relativamente stabile ~0.4–0.7 V"),
    ),
    "011F": PIDSpec(
        pid="011F",
        name="Run Time Since Engine Start",
        unit="s",
        data_bytes=2,
        decoder=lambda b: ((b[0] * 256) + b[1], None, None),
    ),
    "012C": PIDSpec(
        pid="012C",
        name="Commanded EGR",
        unit="%",
        data_bytes=1,
        decoder=lambda b: (round(b[0] * 100.0 / 255.0, 2), None, None),
        healthy_range=HealthyRange(min_value=0.0, max_value=100.0, description="0% al minimo, attivo in crociera"),
    ),
    "012E": PIDSpec(
        pid="012E",
        name="Commanded Evaporative Purge (EVAP)",
        unit="%",
        data_bytes=1,
        decoder=lambda b: (round(b[0] * 100.0 / 255.0, 2), None, None),
        healthy_range=HealthyRange(min_value=0.0, max_value=100.0, description="0% al minimo, spurgo vapori in marcia"),
    ),
    "0130": PIDSpec(
        pid="0130",
        name="Warm-ups Since Codes Cleared",
        unit="count",
        data_bytes=1,
        decoder=lambda b: (b[0], None, None),
    ),
    "0131": PIDSpec(
        pid="0131",
        name="Distance Traveled Since Codes Cleared",
        unit="km",
        data_bytes=2,
        decoder=lambda b: ((b[0] * 256) + b[1], None, None),
    ),
    "013C": PIDSpec(
        pid="013C",
        name="Catalyst Temperature B1S1",
        unit="°C",
        data_bytes=2,
        decoder=lambda b: (round((((b[0] * 256) + b[1]) / 10.0) - 40.0, 1), None, None),
    ),
    "0142": PIDSpec(
        pid="0142",
        name="Control Module Voltage",
        unit="V",
        data_bytes=2,
        decoder=lambda b: (round(((b[0] * 256) + b[1]) / 1000.0, 2), None, None),
        healthy_range=HealthyRange(
            min_value=13.7,
            max_value=14.6,
            description="Motore acceso: 13.8–14.4 V; quadro ON: 12.3–12.6 V",
        ),
        status_evaluator=_eval_voltage,
    ),
    "0144": PIDSpec(
        pid="0144",
        name="Commanded Air-Fuel Equivalence Ratio",
        unit="AFR",
        data_bytes=2,
        decoder=lambda b: (
            round((((b[0] * 256) + b[1]) * 2.0 / 65536.0) * 14.7, 2),
            round(((b[0] * 256) + b[1]) * 2.0 / 65536.0, 3),
            "lambda",
        ),
        healthy_range=HealthyRange(min_value=14.4, max_value=14.9, description="Stechiometrico ~14.7 AFR (lambda ~1.0)"),
    ),
}

VERIFIED_1KRFE_PIDS: tuple[str, ...] = tuple(PID_SPECS.keys())


def _decode_obd_pid(pid_input: str, raw: str, *, mode02: bool) -> TelemetryReading:
    """Shared Mode 01 / Mode 02 Freeze Frame PID decoder."""
    pid_norm = pid_input.strip().upper()[:4] if mode02 else pid_input.strip().upper()
    spec_key = f"01{pid_norm[2:4]}" if (mode02 and len(pid_norm) >= 4) else pid_norm
    spec = PID_SPECS.get(spec_key)
    if spec is None:
        return TelemetryReading(
            pid=pid_norm,
            name=f"Unknown {'Freeze Frame ' if mode02 else ''}PID {pid_norm}",
            raw_hex=raw.strip(),
            status="error",
            note=f"PID {'Freeze Frame ' if mode02 else ''}non censito nel profilo 1KR-FE",
        )

    pid_num = int(spec_key[2:4], 16)
    expected_sid = 0x42 if mode02 else 0x41
    _, payload, neg = first_payload_for_service(
        raw, expected_sid, preferred_ecu="7E8", expected_subfunction=pid_num
    )
    if neg is not None:
        return TelemetryReading(
            pid=pid_norm,
            name=spec.name,
            unit=spec.unit,
            raw_hex=raw.strip(),
            healthy_range=spec.healthy_range,
            status="error",
            note=f"Negative Response {neg.nrc} ({neg.meaning})",
        )

    if payload is None:
        err = is_no_data_or_error(raw) or "NO DATA"
        return TelemetryReading(
            pid=pid_norm,
            name=spec.name,
            unit=spec.unit,
            raw_hex=raw.strip(),
            healthy_range=spec.healthy_range,
            status="no_data",
            note=err,
        )

    data_offset = (3 if len(payload) >= 3 + spec.data_bytes else 2) if mode02 else 2
    if len(payload) < data_offset + spec.data_bytes:
        return TelemetryReading(
            pid=pid_norm,
            name=spec.name,
            unit=spec.unit,
            raw_hex=raw.strip(),
            healthy_range=spec.healthy_range,
            status="error",
            note="Payload insufficiente nella risposta",
        )

    data = list(payload[data_offset : data_offset + spec.data_bytes])
    value, sec_val, sec_unit = spec.decoder(data)
    status = "ok"
    note = None
    if spec.status_evaluator is not None:
        status, note = spec.status_evaluator(value)

    return TelemetryReading(
        pid=pid_norm,
        name=spec.name,
        value=value,
        unit=spec.unit,
        raw_hex=" ".join(f"{x:02X}" for x in payload),
        secondary_value=sec_val,
        secondary_unit=sec_unit,
        healthy_range=spec.healthy_range,
        status=status,  # type: ignore[arg-type]
        note=note,
    )


def decode_pid_response(pid: str, raw: str) -> TelemetryReading:
    """Decode an ELM327 response for a Mode 01 PID (e.g. '010C')."""
    return _decode_obd_pid(pid, raw, mode02=False)


def decode_mode02_dtc(raw: str) -> str | None:
    """Decode SAE J1979 Mode 02 PID 02 (Freeze Frame trigger DTC). Returns None if 0000 or NO DATA."""
    _, payload, neg = first_payload_for_service(
        raw, 0x42, preferred_ecu="7E8", expected_subfunction=0x02
    )
    if neg is not None or payload is None:
        return None
    # Mode 02 format: 42 02 <frame_num> <DTC_H> <DTC_L> (or 42 02 <DTC_H> <DTC_L>)
    data = payload[3:] if len(payload) >= 5 else payload[2:]
    if len(data) < 2 or (data[0] == 0 and data[1] == 0):
        return None
    code, _ = decode_dtc_bytes(data[0], data[1])
    return code


def decode_mode02_pid_response(pid_mode02: str, raw: str) -> TelemetryReading:
    """Decode an ELM327 Mode 02 Freeze Frame PID response (e.g. '020500' or '0205')."""
    return _decode_obd_pid(pid_mode02, raw, mode02=True)


def decode_readiness_0101(raw: str) -> ReadinessReport:
    """Decode SAE J1979 Mode 01 PID 01 (MIL status, DTC count, spark-ignition monitors)."""
    _, payload, neg = first_payload_for_service(
        raw, 0x41, preferred_ecu="7E8", expected_subfunction=0x01
    )
    if neg is not None:
        raise ValueError(f"Mode 0101 ha restituito NRC {neg.nrc} ({neg.meaning})")
    if payload is None or len(payload) < 6:
        raise ValueError(f"Impossibile decodificare Mode 0101 da risposta: {raw!r}")

    a, b, c, d = payload[2], payload[3], payload[4], payload[5]
    mil_on = bool(a & 0x80)
    dtc_count = a & 0x7F
    is_compression = bool(b & 0x08)

    monitors: list[ReadinessMonitor] = [
        ReadinessMonitor(name="Misfire", supported=bool(b & 0x01), ready=not bool(b & 0x10)),
        ReadinessMonitor(name="Fuel System", supported=bool(b & 0x02), ready=not bool(b & 0x20)),
        ReadinessMonitor(name="Components", supported=bool(b & 0x04), ready=not bool(b & 0x40)),
    ]

    spark_monitors = [
        (0, "Catalyst"),
        (1, "Heated Catalyst"),
        (2, "Evaporative System"),
        (3, "Secondary Air System"),
        (4, "A/C Refrigerant"),
        (5, "Oxygen Sensor"),
        (6, "Oxygen Sensor Heater"),
        (7, "EGR / VVT System"),
    ]
    for bit_idx, mon_name in spark_monitors:
        mask = 1 << bit_idx
        supported = bool(c & mask)
        if supported:
            monitors.append(
                ReadinessMonitor(name=mon_name, supported=True, ready=not bool(d & mask))
            )

    return ReadinessReport(
        mil_on=mil_on,
        emissions_dtc_count=dtc_count,
        ignition_type="compression" if is_compression else "spark",
        monitors=monitors,
    )


# ---------------------------------------------------------------------------
# DTC Decoding (OBD Mode 03/07/0A + ISO 14229 UDS 19 02 + Toyota 13)
# ---------------------------------------------------------------------------

_DTC_PREFIXES = ("P", "C", "B", "U")
_DTC_CATEGORIES = ("Powertrain", "Chassis", "Body", "Network")


def decode_dtc_bytes(high_byte: int, low_byte: int) -> tuple[str, str]:
    """Decode two ISO 15031 / ISO 14229 DTC bytes into (code, category).

    Example: ``0x94, 0x23`` -> ``0b1001_0100`` + ``0x23`` -> ``('B1423', 'Body')``.
    """
    prefix_idx = (high_byte >> 6) & 0x03
    second_digit = (high_byte >> 4) & 0x03
    third_digit = high_byte & 0x0F
    code = f"{_DTC_PREFIXES[prefix_idx]}{second_digit}{third_digit:X}{low_byte:02X}"
    return code, _DTC_CATEGORIES[prefix_idx]


def decode_uds_status_flags(status_byte: int) -> DTCStatusFlags:
    """Decode ISO 14229 UDS DTC status availability / bitmask byte."""
    return DTCStatusFlags(
        raw_status=status_byte,
        test_failed=bool(status_byte & 0x01),
        test_failed_this_operation_cycle=bool(status_byte & 0x02),
        pending_dtc=bool(status_byte & 0x04),
        confirmed_dtc=bool(status_byte & 0x08),
        test_not_completed_since_last_clear=bool(status_byte & 0x10),
        test_failed_since_last_clear=bool(status_byte & 0x20),
        test_not_completed_this_operation_cycle=bool(status_byte & 0x40),
        warning_indicator_requested=bool(status_byte & 0x80),
    )


def _build_dtc(
    high_byte: int,
    low_byte: int,
    state: str,
    ftb: int | None = None,
    status_byte: int | None = None,
) -> DiagnosticTroubleCode:
    code, category = decode_dtc_bytes(high_byte, low_byte)
    status_flags = decode_uds_status_flags(status_byte) if status_byte is not None else None
    resolved_state = state
    if status_flags is not None:
        if status_flags.confirmed_dtc:
            resolved_state = "confirmed"
        elif status_flags.pending_dtc:
            resolved_state = "pending"
    desc = KNOWN_DTC_DESCRIPTIONS.get(code, f"Diagnostic Trouble Code {code}")
    return DiagnosticTroubleCode(
        code=code,
        raw_bytes=f"{high_byte:02X} {low_byte:02X}",
        ftb=f"{ftb:02X}" if ftb is not None else None,
        category=category,  # type: ignore[arg-type]
        state=resolved_state,  # type: ignore[arg-type]
        description=desc,
        status_flags=status_flags,
    )


def _extract_dtc_pairs_from_body(body: bytes, *, has_count_byte: bool) -> list[tuple[int, int]]:
    """Extract (high, low) DTC byte pairs from SAE J1979 / Toyota Service 13 response bodies."""
    if not body:
        return []
    if len(body) == 1 and body[0] == 0:
        return []
    if has_count_byte and body[0] * 2 + 1 <= len(body):
        count = body[0]
        pair_bytes = body[1 : 1 + count * 2]
    elif len(body) % 2 == 1:
        count = body[0]
        pair_bytes = body[1 : 1 + count * 2]
    else:
        pair_bytes = body

    pairs: list[tuple[int, int]] = []
    for i in range(0, len(pair_bytes) - 1, 2):
        hi, lo = pair_bytes[i], pair_bytes[i + 1]
        if hi == 0 and lo == 0:
            continue
        pairs.append((hi, lo))
    return pairs


def parse_obd_dtcs(raw: str, mode: str = "03") -> list[DiagnosticTroubleCode]:
    """Parse SAE J1979 Mode 03 (confirmed), 07 (pending), or 0A (permanent) DTCs."""
    mode_norm = mode.strip().upper()
    positive_sid = {"03": 0x43, "07": 0x47, "0A": 0x4A}[mode_norm]
    state = {"03": "confirmed", "07": "pending", "0A": "permanent"}[mode_norm]

    frames = parse_can_frames(raw)
    dtcs: list[DiagnosticTroubleCode] = []
    for ecu_id, payloads in frames.items():
        # ISO 15765-4 CAN frames include a DTC-count byte before pairs
        has_count = ecu_id != "UNKNOWN"
        for payload in payloads:
            if not payload or payload[0] != positive_sid:
                continue
            for hi, lo in _extract_dtc_pairs_from_body(payload[1:], has_count_byte=has_count):
                dtcs.append(_build_dtc(hi, lo, state=state))
    return dtcs


def parse_uds_19_02_dtcs(raw: str) -> tuple[list[DiagnosticTroubleCode], NegativeResponse | None]:
    """Parse ISO 14229 Service 0x19 sub-function 0x02 (59 02 <mask> [H L FTB status]...)."""
    frames = parse_can_frames(raw)
    dtcs: list[DiagnosticTroubleCode] = []
    first_neg: NegativeResponse | None = None
    found_positive = False

    for payloads in frames.values():
        for payload in payloads:
            if len(payload) >= 3 and payload[0] == 0x59 and payload[1] == 0x02:
                found_positive = True
                records = payload[3:]
                for i in range(0, len(records) - 3, 4):
                    hi, lo, ftb, status_byte = (
                        records[i],
                        records[i + 1],
                        records[i + 2],
                        records[i + 3],
                    )
                    if hi == 0 and lo == 0:
                        continue
                    dtcs.append(_build_dtc(hi, lo, state="stored", ftb=ftb, status_byte=status_byte))
            else:
                neg = extract_negative_response(payload)
                if neg is not None and first_neg is None:
                    first_neg = neg

    if found_positive:
        return dtcs, None
    return [], first_neg


def parse_toyota_13_dtcs(raw: str) -> tuple[list[DiagnosticTroubleCode], NegativeResponse | None]:
    """Parse KWP/Toyota Service 0x13 ReadDTCs (53 <count> [<DTC_H> <DTC_L>]...)."""
    frames = parse_can_frames(raw)
    dtcs: list[DiagnosticTroubleCode] = []
    first_neg: NegativeResponse | None = None
    found_positive = False

    for payloads in frames.values():
        for payload in payloads:
            if len(payload) >= 2 and payload[0] == 0x53:
                found_positive = True
                for hi, lo in _extract_dtc_pairs_from_body(payload[1:], has_count_byte=True):
                    dtcs.append(_build_dtc(hi, lo, state="confirmed"))
            else:
                neg = extract_negative_response(payload)
                if neg is not None and first_neg is None:
                    first_neg = neg

    if found_positive:
        return dtcs, None
    return [], first_neg


# ---------------------------------------------------------------------------
# Mode 09 Decoding (Calibration ID, CVN, VIN, ECU Name)
# ---------------------------------------------------------------------------


def decode_mode09_ascii(raw: str, pid: str) -> str | None:
    """Decode ASCII text responses from Mode 09 (0902 VIN, 0904 CALID, 090A ECU Name)."""
    pid_clean = pid.strip().upper()
    if not re.fullmatch(r"09[0-9A-F]{2}", pid_clean):
        raise ValueError(f"PID Mode 09 non valido: {pid!r}")
    pid_byte = int(pid_clean[2:4], 16)
    _, payload, _ = first_payload_for_service(
        raw, 0x49, preferred_ecu="7E8", expected_subfunction=pid_byte
    )
    if payload is None or len(payload) < 4:
        return None

    # payload[2] is NODI item count; extract printable ASCII across item bytes
    result = extract_ascii_text(payload[3:])
    return result or None


def decode_mode09_cvn(raw: str) -> str | None:
    """Decode Mode 09 PID 06 (CVN 4-byte hex checksum)."""
    _, payload, _ = first_payload_for_service(
        raw, 0x49, preferred_ecu="7E8", expected_subfunction=0x06
    )
    if payload is None or len(payload) < 7:
        return None

    nodi = max(1, payload[2])
    cvn_bytes = payload[3 : 3 + nodi * 4]
    if len(cvn_bytes) < 4:
        return None
    return "".join(f"{b:02X}" for b in cvn_bytes)


# ---------------------------------------------------------------------------
# Mode 21 (Toyota Manufacturer-Specific Data) Safe Decoder
# ---------------------------------------------------------------------------


def decode_mode21_response(pid: str, raw: str) -> Mode21ProbeItem:
    """Safely parse Toyota Mode 21 response, degrading cleanly on NO DATA or 7F NRC."""
    pid_norm = pid.strip().upper()
    if not re.fullmatch(r"21[0-9A-F]{2}", pid_norm):
        return Mode21ProbeItem(
            pid=pid_norm,
            status="error",
            raw_hex=raw.strip(),
            interpretation=f"PID Mode 21 non valido: {pid!r}",
        )

    pid_byte = int(pid_norm[2:4], 16)
    _, payload, neg = first_payload_for_service(raw, 0x61, expected_subfunction=pid_byte)
    if neg is not None:
        return Mode21ProbeItem(
            pid=pid_norm,
            status="negative_response",
            raw_hex=raw.strip(),
            negative_response=neg,
            interpretation=f"Centralina ha risposto {neg.nrc} ({neg.meaning})",
        )

    if payload is None:
        err = is_no_data_or_error(raw)
        if err is not None:
            return Mode21ProbeItem(
                pid=pid_norm,
                status="no_data",
                raw_hex=raw.strip(),
                interpretation=f"PID non supportato o nessuna risposta ({err})",
            )
        return Mode21ProbeItem(
            pid=pid_norm,
            status="error",
            raw_hex=raw.strip(),
            interpretation="Risposta Mode 21 non riconosciuta o PID mismatch",
        )

    data_bytes = list(payload[2:])
    return Mode21ProbeItem(
        pid=pid_norm,
        status="ok",
        raw_hex=" ".join(f"{x:02X}" for x in payload),
        payload_bytes=data_bytes,
        interpretation=f"Dati grezzi ({len(data_bytes)} byte): "
        + " ".join(f"0x{b:02X}" for b in data_bytes),
    )
