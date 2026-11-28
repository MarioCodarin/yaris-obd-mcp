"""Pydantic schemas and Toyota Yaris XP130 (1KR-FE) vehicle baseline definitions."""

from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, Field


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
