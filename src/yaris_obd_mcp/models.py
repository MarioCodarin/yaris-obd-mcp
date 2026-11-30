"""Pydantic schemas and Toyota Yaris XP130 (1KR-FE) vehicle baseline definitions."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class ECUMapping(BaseModel):
    """CAN bus addressing and metadata for an onboard ECU."""

    key: str
    name: str
    tx_header: str
    rx_header: str
    part_number_suffix: str | None = None
    calibration_id: str | None = None
    cvn: str | None = None
    notes: str | None = None


class PassiveModuleInfo(BaseModel):
    """Additional CAN modules identified on the Yaris XP130."""

    name: str
    part_number_suffix: str
    calibration_id: str | None = None


class VehicleProfile(BaseModel):
    """Static technical baseline for the user's Toyota Yaris XP130 (KSP130)."""

    model: str = "Toyota Yaris XP130 (KSP130) 2012"
    engine: str = "1.0 1KR-FE 69 CV Euro 5B, benzina, cambio manuale 5 marce"
    plate: str = "EN921CB"
    ecu_part_number: str = "89661-0DF10"
    protocol: str = "ISO 15765-4 CAN (11 bit ID, 500 kbaud)"
    elm_protocol_code: str = "ATSP6"
    baseline_odometer_km: int = 129688
    ecus: dict[str, ECUMapping] = Field(
        default_factory=lambda: {
            "ecm": ECUMapping(
                key="ecm",
                name="ECM (Motore 1KR-FE)",
                tx_header="7E0",
                rx_header="7E8",
                part_number_suffix="DF10",
                calibration_id="30DA4100",
                cvn="0F0D1224",
                notes="ECU Bosch 89661-0DF10, usa sensore MAP (non MAF).",
            ),
            "abs_vsc": ECUMapping(
                key="abs_vsc",
                name="ABS / VSC",
                tx_header="7B0",
                rx_header="7B8",
                part_number_suffix="D170",
            ),
            "hvac": ECUMapping(
                key="hvac",
                name="Climate / Heater (HVAC)",
                tx_header="7C4",
                rx_header="7CC",
                part_number_suffix="2680",
            ),
        }
    )
    other_modules: list[PassiveModuleInfo] = Field(
        default_factory=lambda: [
            PassiveModuleInfo(name="SRS / Airbag", part_number_suffix="D300"),
            PassiveModuleInfo(name="Steering EMPS", part_number_suffix="D292"),
            PassiveModuleInfo(name="Charging Control", part_number_suffix="D020"),
            PassiveModuleInfo(
                name="Dashboard", part_number_suffix="DR50", calibration_id="8380052M5044"
            ),
            PassiveModuleInfo(
                name="BCM", part_number_suffix="D110", calibration_id="892210D110040001"
            ),
            PassiveModuleInfo(name="Multimedia", part_number_suffix="D010"),
            PassiveModuleInfo(name="Driver Door", part_number_suffix="0010"),
        ]
    )


YARIS_PROFILE = VehicleProfile()


class HealthyRange(BaseModel):
    """Expected operating range on the healthy 1KR-FE baseline."""

    min_value: float | None = None
    max_value: float | None = None
    description: str


class TelemetryReading(BaseModel):
    """Decoded single OBD-II Mode 01/02 PID reading."""

    pid: str
    name: str
    value: float | int | str | None = None
    unit: str = ""
    raw_hex: str = ""
    secondary_value: float | None = None
    secondary_unit: str | None = None
    healthy_range: HealthyRange | None = None
    status: Literal["ok", "warming", "warning", "no_data", "error"] = "ok"
    note: str | None = None


class TelemetrySnapshot(BaseModel):
    """Aggregated telemetry response from the ECM (7E8)."""

    vehicle: str = YARIS_PROFILE.model
    ecu_header: str = "7E8"
    readings: list[TelemetryReading] = Field(default_factory=list)
    summary_notes: list[str] = Field(default_factory=list)


class DTCStatusFlags(BaseModel):
    """Decoded ISO 14229 UDS DTC status mask bits."""

    raw_status: int
    test_failed: bool = False
    test_failed_this_operation_cycle: bool = False
    pending_dtc: bool = False
    confirmed_dtc: bool = False
    test_not_completed_since_last_clear: bool = False
    test_failed_since_last_clear: bool = False
    test_not_completed_this_operation_cycle: bool = False
    warning_indicator_requested: bool = False


class DiagnosticTroubleCode(BaseModel):
    """Decoded OBD-II or UDS/Toyota DTC."""

    code: str
    raw_bytes: str
    ftb: str | None = None
    category: Literal["Powertrain", "Chassis", "Body", "Network"]
    state: Literal["confirmed", "pending", "permanent", "stored", "unknown"] = "unknown"
    description: str
    status_flags: DTCStatusFlags | None = None


class NegativeResponse(BaseModel):
    """Decoded UDS 0x7F Negative Response Code."""

    service_id: str
    nrc: str
    meaning: str


class ECUScanResult(BaseModel):
    """Diagnostic scan result for a single ECU."""

    ecu_key: str
    ecu_name: str
    tx_header: str
    rx_header: str
    reachable: bool = True
    dtcs: list[DiagnosticTroubleCode] = Field(default_factory=list)
    raw_responses: dict[str, str] = Field(default_factory=dict)
    negative_responses: list[NegativeResponse] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class MultiECUDiagnosticReport(BaseModel):
    """Full multi-ECU DTC report across ECM, ABS/VSC, and HVAC."""

    vehicle: str = YARIS_PROFILE.model
    total_dtcs: int = 0
    ecu_results: list[ECUScanResult] = Field(default_factory=list)


class ReadinessMonitor(BaseModel):
    """Single OBD-II Mode 0101 readiness monitor status."""

    name: str
    supported: bool
    ready: bool


class ReadinessReport(BaseModel):
    """Mode 0101 MIL and emissions readiness summary."""

    mil_on: bool
    emissions_dtc_count: int
    ignition_type: Literal["spark", "compression"] = "spark"
    monitors: list[ReadinessMonitor] = Field(default_factory=list)
    warmups_since_clear: int | None = None
    distance_since_clear_km: int | None = None
    run_time_since_start_s: int | None = None


class ECUInfo(BaseModel):
    """Mode 09 & UDS identification metadata."""

    vin: str | None = None
    calibration_id: str | None = None
    cvn: str | None = None
    ecu_name: str | None = None
    secondary_ecus: dict[str, dict[str, str]] = Field(default_factory=dict)
    raw_responses: dict[str, str] = Field(default_factory=dict)


class Mode21ProbeItem(BaseModel):
    """Result of probing a manufacturer-specific Mode 21 PID."""

    pid: str
    status: Literal["ok", "no_data", "negative_response", "error"]
    raw_hex: str = ""
    payload_bytes: list[int] = Field(default_factory=list)
    negative_response: NegativeResponse | None = None
    interpretation: str | None = None


class HVACDiagnosticsReport(BaseModel):
    """Detailed diagnostics for Climate/Heater ECU (7C4 -> 7CC)."""

    ecu_name: str = "Climate / Heater (HVAC)"
    tx_header: str = "7C4"
    rx_header: str = "7CC"
    part_number_suffix: str = "2680"
    dtcs: list[DiagnosticTroubleCode] = Field(default_factory=list)
    mode21_probes: list[Mode21ProbeItem] = Field(default_factory=list)
    troubleshooting_notes: list[str] = Field(default_factory=list)


class BLEDeviceInfo(BaseModel):
    """Discovered macOS CoreBluetooth BLE device."""

    name: str
    address: str
    rssi: int | None = None
    service_uuids: list[str] = Field(default_factory=list)
    is_probable_obd: bool = False


class AdapterStatus(BaseModel):
    """Current connection and GATT discovery state."""

    mode: Literal["ble", "mock"]
    connected: bool
    device_name: str | None = None
    device_address: str | None = None
    service_uuid: str | None = None
    notify_char_uuid: str | None = None
    write_char_uuid: str | None = None
    write_with_response: bool | None = None
    protocol: str | None = None
    elm_version: str | None = None
    adapter_voltage: str | None = None
    vehicle_profile: VehicleProfile = Field(default_factory=lambda: YARIS_PROFILE)


class FreezeFrameReport(BaseModel):
    """OBD-II Mode 02 Freeze Frame snapshot captured at last ECM DTC trigger."""

    vehicle: str = YARIS_PROFILE.model
    dtc_code: str | None = None
    readings: list[TelemetryReading] = Field(default_factory=list)
    raw_responses: dict[str, str] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


class TelemetrySampleInput(BaseModel):
    """Time-series telemetry sample recorded in-car or mocked."""

    timestamp: str
    rpm: float | None = None
    coolant_temp_c: float | None = None
    stft: float | None = None
    ltft: float | None = None
    map_kpa: float | None = None
    voltage_v: float | None = None
    throttle_pct: float | None = None
    raw_json: dict[str, Any] = Field(default_factory=dict)


class TelemetrySampleRecord(TelemetrySampleInput):
    """Persisted SQLite telemetry sample row."""

    id: int
    session_id: int


class DTCSnapshotItem(BaseModel):
    """Flattened DTC record stored in SQLite for historical queries."""

    ecu: str
    code: str
    status: str
    description: str
    raw_json: dict[str, Any] = Field(default_factory=dict)


class SessionSyncPayload(BaseModel):
    """Payload sent by YarisOBD iOS app (POST /api/sessions/sync)."""

    client_session_uuid: str | None = Field(default=None, max_length=64)
    timestamp: str | None = None
    odometer_km: int | None = Field(default=None, ge=0)
    source: Literal["ble", "remote_http", "mock"] = "ble"
    telemetry: TelemetrySnapshot | None = None
    samples: list[TelemetrySampleInput] = Field(default_factory=list, max_length=5000)
    dtcs: MultiECUDiagnosticReport | None = None
    readiness: ReadinessReport | None = None
    hvac: HVACDiagnosticsReport | None = None
    freeze_frame: FreezeFrameReport | None = None
    ecu_info: ECUInfo | None = None
    notes: str | None = None


class SessionSummaryRecord(BaseModel):
    """Summary metadata for a stored diagnostic session."""

    id: int
    client_session_uuid: str | None = None
    timestamp: str
    odometer_km: int | None = None
    source: Literal["ble", "remote_http", "mock"]
    dtc_count: int = 0
    sample_count: int = 0
    coolant_temp_c: float | None = None
    voltage_v: float | None = None
    ltft: float | None = None
    notes: str | None = None


class SessionDetailRecord(SessionSummaryRecord):
    """Full stored session including samples, DTCs, and last diagnostic snapshots."""

    samples: list[TelemetrySampleRecord] = Field(default_factory=list)
    dtcs: list[DTCSnapshotItem] = Field(default_factory=list)
    telemetry_snapshot: TelemetrySnapshot | None = None
    multi_ecu_report: MultiECUDiagnosticReport | None = None
    readiness_report: ReadinessReport | None = None
    hvac_report: HVACDiagnosticsReport | None = None
    freeze_frame_report: FreezeFrameReport | None = None
    ecu_info: ECUInfo | None = None


class MaintenanceLogRequest(BaseModel):
    """Request to format a Markdown entry for 04_Registro_interventi.md."""

    odometer_km: int = Field(ge=0)
    session_id: int | None = None
    note: str | None = None


class MaintenanceLogResponse(BaseModel):
    """Formatted Markdown line ready for 04_Registro_interventi.md."""

    odometer_km: int
    session_id: int | None = None
    markdown_row: str


class AIAnalyzeRequest(BaseModel):
    """Request for technical analysis via OpenRouter Claude Haiku."""

    prompt: str = Field(min_length=1, max_length=4000)
    session_id: int | None = None
    compare_session_id: int | None = None
    include_latest_snapshot: bool = True
    telemetry: TelemetrySnapshot | None = None
    dtcs: MultiECUDiagnosticReport | None = None
    readiness: ReadinessReport | None = None
    freeze_frame: FreezeFrameReport | None = None
    hvac: HVACDiagnosticsReport | None = None

    @field_validator("prompt")
    @classmethod
    def _prompt_must_not_be_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Il prompt AI non può essere vuoto.")
        return stripped


class AIExplainTermRequest(BaseModel):
    """Request for plain-Italian explanation of an OBD/automotive term with optional car context."""

    term: str = Field(min_length=1, max_length=300)
    context: str | None = Field(default=None, max_length=1000)
    telemetry: TelemetrySnapshot | None = None
    dtcs: MultiECUDiagnosticReport | None = None
    readiness: ReadinessReport | None = None
    freeze_frame: FreezeFrameReport | None = None
    hvac: HVACDiagnosticsReport | None = None

    @field_validator("term")
    @classmethod
    def _term_must_not_be_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Il termine da spiegare non può essere vuoto.")
        return stripped


class AIAnalyzeResponse(BaseModel):
    """Response from OpenRouter Claude Haiku technical analyst."""

    analysis_id: int
    session_id: int | None = None
    timestamp: str
    model: str
    prompt: str
    response: str


MAX_REVIEW_SUMMARY_CHARS = 20_000


class SessionReviewRequest(BaseModel):
    """Request for the post-session review (car health + driving coach)."""

    session_id: int | None = None
    client_session_uuid: str | None = Field(default=None, max_length=64)
    summary: dict[str, Any]
    language: str = Field(default="it", max_length=8)

    @field_validator("summary")
    @classmethod
    def _summary_must_be_usable(cls, value: dict[str, Any]) -> dict[str, Any]:
        if not value:
            raise ValueError("summary non può essere vuoto.")
        try:
            size = len(json.dumps(value, ensure_ascii=False))
        except (TypeError, ValueError) as exc:
            raise ValueError("summary deve essere serializzabile in JSON.") from exc
        if size > MAX_REVIEW_SUMMARY_CHARS:
            raise ValueError(f"summary troppo grande (max {MAX_REVIEW_SUMMARY_CHARS} caratteri JSON).")
        return value


class SessionReviewFinding(BaseModel):
    title: str
    detail: str
    action: str


class SessionReviewHealth(BaseModel):
    headline: str
    status: Literal["ok", "attention", "urgent"]
    findings: list[SessionReviewFinding] = Field(default_factory=list, max_length=4)


class SessionReviewPoint(BaseModel):
    title: str
    detail: str


class SessionReviewCoaching(BaseModel):
    headline: str
    score_comment: str
    points: list[SessionReviewPoint] = Field(default_factory=list, max_length=4)


class SessionReviewResponse(BaseModel):
    """Strict contract returned by POST /api/ai/session-review."""

    health: SessionReviewHealth
    coaching: SessionReviewCoaching
    summary: str
    model: str
    analysis_id: int


class TrendPoint(BaseModel):
    session_id: int
    timestamp: str
    source: str
    value: float
    sample_count: int


class TrendResponse(BaseModel):
    metric: Literal["ltft", "stft", "voltage", "coolant"]
    unit: str
    days: int
    count: int
    min: float | None = None
    max: float | None = None
    avg: float | None = None
    points: list[TrendPoint]


class DTCHistoryItem(BaseModel):
    code: str
    first_seen: str
    last_seen: str
    sessions_count: int
    ecus: list[str]
    description: str | None = None


class HealthResponse(BaseModel):
    """Public health status response."""

    status: Literal["ok"] = "ok"
    mode: Literal["sync", "mock", "ble"]
    version: str
    latest_sync_at: str | None = None
    db_ok: bool = True


class ErrorLogEntry(BaseModel):
    """One line from the server rotating error log, returned by GET /api/logs/errors."""

    ts: str
    level: str
    logger: str
    msg: str


class OBDStatusResponse(BaseModel):
    """API wrapper around AdapterStatus + sync state."""

    data_source: Literal["sync", "mock", "ble"]
    last_sync_at: str | None = None
    adapter: AdapterStatus
