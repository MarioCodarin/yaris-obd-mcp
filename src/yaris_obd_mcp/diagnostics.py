"""Shared diagnostic orchestration routines used by both MCP tools and CLI live-check."""

from __future__ import annotations

from typing import Literal

from yaris_obd_mcp.models import (
    YARIS_PROFILE,
    DiagnosticTroubleCode,
    ECUInfo,
    ECUScanResult,
    FreezeFrameReport,
    HVACDiagnosticsReport,
    Mode21ProbeItem,
    MultiECUDiagnosticReport,
    NegativeResponse,
    ReadinessReport,
    TelemetryReading,
    TelemetrySnapshot,
)
from yaris_obd_mcp.obd_decoder import (
    VERIFIED_1KRFE_PIDS,
    decode_mode02_dtc,
    decode_mode02_pid_response,
    decode_mode09_ascii,
    decode_mode09_cvn,
    decode_mode21_response,
    decode_pid_response,
    decode_readiness_0101,
    extract_ascii_text,
    first_payload_for_service,
    is_no_data_or_error,
    parse_obd_dtcs,
    parse_toyota_13_dtcs,
    parse_uds_19_02_dtcs,
)
from yaris_obd_mcp.transport import ELM327Transport

PID_GROUPS: dict[str, tuple[str, ...]] = {
    "all": VERIFIED_1KRFE_PIDS,
    "engine": ("0104", "0105", "010B", "010C", "010D", "010E", "010F", "0111"),
    "fuel_trim": ("0106", "0107", "0114", "0115", "0144"),
    "electrical": ("0142", "011F", "0130", "0131"),
    "emissions": ("0114", "0115", "012C", "012E", "013C", "0144", "0130", "0131"),
}

DEFAULT_HVAC_MODE21_PIDS: tuple[str, ...] = (
    "2101",
    "2110",
    "2120",
    "2121",
    "2129",
    "2130",
    "213C",
)


def dedupe_dtcs(dtcs: list[DiagnosticTroubleCode]) -> list[DiagnosticTroubleCode]:
    """Deduplicate DTCs by (code, state), preferring entries with UDS status flags."""
    seen: dict[tuple[str, str], DiagnosticTroubleCode] = {}
    for dtc in dtcs:
        key = (dtc.code, dtc.state)
        if key not in seen or (dtc.status_flags is not None and seen[key].status_flags is None):
            seen[key] = dtc
    return list(seen.values())


async def query_uds_or_toyota_dtcs(
    transport: ELM327Transport,
    tx_header: str,
    rx_header: str,
) -> tuple[list[DiagnosticTroubleCode], dict[str, str], list[NegativeResponse], list[str]]:
    """Query UDS 19 02 (with 08 retry on subfunction/range NRCs) and fallback to Toyota Service 13."""
    raw_responses: dict[str, str] = {}
    negatives: list[NegativeResponse] = []
    notes: list[str] = []
    collected: list[DiagnosticTroubleCode] = []

    async with transport.ecu_session(tx_header, rx_header):
        raw_19 = await transport.send_command("19 02 FF", timeout=4.0)
        raw_responses["19 02 FF"] = raw_19
        dtcs_19, neg_19 = parse_uds_19_02_dtcs(raw_19)
        uds_succeeded = neg_19 is None and is_no_data_or_error(raw_19) is None

        if neg_19 is not None:
            negatives.append(neg_19)
            if neg_19.nrc in ("0x12", "0x13", "0x31"):
                raw_19_08 = await transport.send_command("19 02 08", timeout=4.0)
                raw_responses["19 02 08"] = raw_19_08
                dtcs_19_08, neg_19_08 = parse_uds_19_02_dtcs(raw_19_08)
                if neg_19_08 is not None:
                    negatives.append(neg_19_08)
                elif is_no_data_or_error(raw_19_08) is None:
                    uds_succeeded = True
                    collected.extend(dtcs_19_08)
        else:
            collected.extend(dtcs_19)

        # Fallback to Toyota Service 13 only when UDS 19 02 did not return a valid positive frame
        if not uds_succeeded:
            raw_13 = await transport.send_command("13", timeout=4.0)
            raw_responses["13"] = raw_13
            dtcs_13, neg_13 = parse_toyota_13_dtcs(raw_13)
            if neg_13 is not None:
                negatives.append(neg_13)
            collected.extend(dtcs_13)

    if all(is_no_data_or_error(v) is not None for v in raw_responses.values()) and not negatives:
        notes.append(f"Nessuna risposta su {tx_header}->{rx_header} (NO DATA).")

    return dedupe_dtcs(collected), raw_responses, negatives, notes


async def collect_live_telemetry(
    transport: ELM327Transport,
    group: Literal["all", "engine", "fuel_trim", "electrical", "emissions"] = "all",
    pids: list[str] | None = None,
) -> TelemetrySnapshot:
    """Read verified 1KR-FE ECM PIDs and evaluate against the healthy baseline."""
    target_pids = (
        [p.strip().upper() for p in pids] if pids else list(PID_GROUPS.get(group, VERIFIED_1KRFE_PIDS))
    )
    readings: list[TelemetryReading] = []
    notes: list[str] = []

    async with transport.ecu_session("7E0", "7E8"):
        for pid in target_pids:
            raw = await transport.send_command(pid, timeout=3.0)
            reading = decode_pid_response(pid, raw)
            readings.append(reading)
            if reading.status in ("warning", "error") and reading.note:
                notes.append(f"{reading.pid} ({reading.name}): {reading.note}")
            elif reading.status == "warming" and reading.note:
                notes.append(f"{reading.pid}: {reading.note}")

    if not readings:
        notes.append("Nessun PID richiesto.")
    elif all(r.status in ("no_data", "error") for r in readings):
        notes.append("Nessun dato valido ricevuto dall'ECM (verifica quadro ON / protocollo ATSP6).")
    elif not notes:
        notes.append("Tutti i parametri letti rientrano nei range sani della baseline 1KR-FE.")

    return TelemetrySnapshot(readings=readings, summary_notes=notes)


async def collect_readiness(transport: ELM327Transport) -> ReadinessReport:
    """Read Mode 0101 MIL/monitors and trip counters."""
    async with transport.ecu_session("7E0", "7E8"):
        raw_0101 = await transport.send_command("0101", timeout=3.0)
        report = decode_readiness_0101(raw_0101)

        warmups = decode_pid_response("0130", await transport.send_command("0130"))
        dist = decode_pid_response("0131", await transport.send_command("0131"))
        runtime = decode_pid_response("011F", await transport.send_command("011F"))

    if isinstance(warmups.value, (int, float)):
        report.warmups_since_clear = int(warmups.value)
    if isinstance(dist.value, (int, float)):
        report.distance_since_clear_km = int(dist.value)
    if isinstance(runtime.value, (int, float)):
        report.run_time_since_start_s = int(runtime.value)

    return report


async def collect_ecu_info(
    transport: ELM327Transport, include_secondary_ecus: bool = True
) -> ECUInfo:
    """Read Mode 09 metadata on ECM and optional UDS part numbers on secondary ECUs."""
    raw_responses: dict[str, str] = {}
    async with transport.ecu_session("7E0", "7E8"):
        for pid in ("0904", "0906", "0902", "090A"):
            raw_responses[pid] = await transport.send_command(pid, timeout=4.0)

    secondary: dict[str, dict[str, str]] = {}
    if include_secondary_ecus:
        for ecu_key in ("abs_vsc", "hvac"):
            ecu = YARIS_PROFILE.ecus[ecu_key]
            async with transport.ecu_session(ecu.tx_header, ecu.rx_header):
                raw_part = await transport.send_command("22 F1 87", timeout=3.0)
            _, payload, _ = first_payload_for_service(
                raw_part, 0x62, preferred_ecu=ecu.rx_header, expected_subfunction=0xF1
            )
            part_str = None
            if payload and len(payload) > 3 and payload[1:3] == b"\xF1\x87":
                part_str = extract_ascii_text(payload[3:]) or None
            secondary[ecu_key] = {
                "name": ecu.name,
                "tx_rx": f"{ecu.tx_header}->{ecu.rx_header}",
                "part_number": part_str or ecu.part_number_suffix or "N/D",
            }

    return ECUInfo(
        vin=decode_mode09_ascii(raw_responses["0902"], "0902"),
        calibration_id=decode_mode09_ascii(raw_responses["0904"], "0904"),
        cvn=decode_mode09_cvn(raw_responses["0906"]),
        ecu_name=decode_mode09_ascii(raw_responses["090A"], "090A"),
        secondary_ecus=secondary,
        raw_responses=raw_responses,
    )


async def collect_multi_ecu_dtcs(transport: ELM327Transport) -> MultiECUDiagnosticReport:
    """Scan ECM (7E0->7E8), ABS/VSC (7B0->7B8), and Climate/HVAC (7C4->7CC)."""
    results: list[ECUScanResult] = []

    ecm = YARIS_PROFILE.ecus["ecm"]
    ecm_raw: dict[str, str] = {}
    ecm_dtcs: list[DiagnosticTroubleCode] = []
    ecm_negs: list[NegativeResponse] = []
    async with transport.ecu_session(ecm.tx_header, ecm.rx_header):
        for mode_cmd in ("03", "07", "0A"):
            raw = await transport.send_command(mode_cmd, timeout=4.0)
            ecm_raw[mode_cmd] = raw
            ecm_dtcs.extend(parse_obd_dtcs(raw, mode=mode_cmd))
        raw_19 = await transport.send_command("19 02 FF", timeout=4.0)
        ecm_raw["19 02 FF"] = raw_19
        uds_dtcs, neg = parse_uds_19_02_dtcs(raw_19)
        if neg is not None:
            ecm_negs.append(neg)
        ecm_dtcs.extend(uds_dtcs)

    results.append(
        ECUScanResult(
            ecu_key=ecm.key,
            ecu_name=ecm.name,
            tx_header=ecm.tx_header,
            rx_header=ecm.rx_header,
            reachable=any(is_no_data_or_error(v) is None for v in ecm_raw.values()),
            dtcs=dedupe_dtcs(ecm_dtcs),
            raw_responses=ecm_raw,
            negative_responses=ecm_negs,
        )
    )

    for ecu_key in ("abs_vsc", "hvac"):
        ecu = YARIS_PROFILE.ecus[ecu_key]
        dtcs, raw_map, negs, notes = await query_uds_or_toyota_dtcs(
            transport, ecu.tx_header, ecu.rx_header
        )
        reachable = any(is_no_data_or_error(v) is None for v in raw_map.values())
        results.append(
            ECUScanResult(
                ecu_key=ecu.key,
                ecu_name=ecu.name,
                tx_header=ecu.tx_header,
                rx_header=ecu.rx_header,
                reachable=reachable,
                dtcs=dtcs,
                raw_responses=raw_map,
                negative_responses=negs,
                notes=notes,
            )
        )

    total = sum(len(r.dtcs) for r in results)
    return MultiECUDiagnosticReport(total_dtcs=total, ecu_results=results)


async def collect_hvac_diagnostics(
    transport: ELM327Transport, mode21_pids: list[str] | None = None
) -> HVACDiagnosticsReport:
    """Run dedicated Climate/HVAC (7C4->7CC) DTC check and safe Mode 21 probe."""
    hvac = YARIS_PROFILE.ecus["hvac"]
    dtcs, _, _, _ = await query_uds_or_toyota_dtcs(transport, hvac.tx_header, hvac.rx_header)

    probe_pids = (
        [p.strip().upper() for p in mode21_pids]
        if mode21_pids
        else list(DEFAULT_HVAC_MODE21_PIDS)
    )
    probes: list[Mode21ProbeItem] = []
    async with transport.ecu_session(hvac.tx_header, hvac.rx_header):
        for pid in probe_pids:
            raw = await transport.send_command(pid, timeout=2.5)
            probes.append(decode_mode21_response(pid, raw))

    notes: list[str] = []
    if any(d.code == "B1423" for d in dtcs):
        notes.extend(
            [
                "DTC B1423 rilevato su 7C4->7CC: pressione refrigerante anomala (< 0.176 MPa o > 3.03 MPa) oppure circuito aperto/corto sul sensore pressione A/C.",
                "Verificare prima la carica di gas refrigerante R134a con manometri A/C (una carica bassa attiva B1423 e blocca la frizione compressore).",
                "Controllare connettore a 3 pin e cablaggio del sensore di pressione sulla linea di alta pressione vicino al condensatore.",
            ]
        )
    elif not dtcs:
        notes.append("Nessun DTC attivo nella centralina Climate/HVAC (7C4->7CC).")

    return HVACDiagnosticsReport(
        dtcs=dtcs,
        mode21_probes=probes,
        troubleshooting_notes=notes,
    )


DEFAULT_FREEZE_FRAME_PIDS: tuple[str, ...] = (
    "020400",
    "020500",
    "020600",
    "020700",
    "020B00",
    "020C00",
    "020D00",
    "021100",
)


async def collect_freeze_frame(transport: ELM327Transport) -> FreezeFrameReport:
    """Read OBD-II Mode 02 Freeze Frame DTC and snapshot PIDs from ECM (7E0->7E8)."""
    raw_responses: dict[str, str] = {}
    readings: list[TelemetryReading] = []
    notes: list[str] = []

    async with transport.ecu_session("7E0", "7E8"):
        raw_0202 = await transport.send_command("020200", timeout=3.0)
        raw_responses["020200"] = raw_0202
        dtc_code = decode_mode02_dtc(raw_0202)
        if dtc_code is not None:
            for cmd in DEFAULT_FREEZE_FRAME_PIDS:
                raw_pid = await transport.send_command(cmd, timeout=3.0)
                raw_responses[cmd] = raw_pid
                readings.append(decode_mode02_pid_response(cmd, raw_pid))

    if dtc_code is None:
        notes.append("Nessun Freeze Frame attivo nell'ECM (nessun DTC motore memorizzato).")
    else:
        notes.append(f"Freeze Frame registrato per DTC {dtc_code}.")

    return FreezeFrameReport(
        dtc_code=dtc_code,
        readings=readings,
        raw_responses=raw_responses,
        notes=notes,
    )
