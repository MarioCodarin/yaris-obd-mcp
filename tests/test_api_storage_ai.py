"""Tests for SQLite storage, FastAPI HTTP endpoints, Mode 02 freeze frame, and OpenRouter AI."""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException

from yaris_obd_mcp.ai_analyst import OPENROUTER_URL, YARIS_SYSTEM_PROMPT
from yaris_obd_mcp.api_server import _detach_file_logging, create_app
from yaris_obd_mcp.diagnostics import collect_freeze_frame
from yaris_obd_mcp.mock_transport import MockELM327Transport
from yaris_obd_mcp.models import (
    DiagnosticTroubleCode,
    ECUScanResult,
    MultiECUDiagnosticReport,
    SessionSyncPayload,
    TelemetryReading,
    TelemetrySampleInput,
    TelemetrySnapshot,
)
from yaris_obd_mcp.obd_decoder import decode_mode02_dtc, decode_mode02_pid_response
from yaris_obd_mcp.storage import YarisStorage


def test_mode02_freeze_frame_decoding() -> None:
    assert decode_mode02_dtc("7E8 05 42 02 00 00 00") is None
    assert decode_mode02_dtc("7E8 05 42 02 00 01 71") == "P0171"

    coolant = decode_mode02_pid_response("020500", "7E8 04 42 05 00 80")
    assert coolant.pid == "0205"
    assert coolant.value == 88
    assert coolant.status == "ok"

    rpm = decode_mode02_pid_response("020C00", "7E8 05 42 0C 00 0D 6C")
    assert rpm.pid == "020C"
    assert rpm.value == 859.0


@pytest.mark.asyncio
async def test_sqlite_storage_lifecycle(tmp_path: Path) -> None:
    db_file = tmp_path / "test_yaris.db"
    storage = YarisStorage(db_path=db_file)
    await storage.init_db_async()
    try:
        assert await storage.health_check() is True

        payload = SessionSyncPayload(
            timestamp="2026-11-28T19:30:00+00:00",
            odometer_km=129750,
            source="ble",
            telemetry=TelemetrySnapshot(
                readings=[
                    TelemetryReading(pid="0105", name="Engine Coolant Temperature", value=89, unit="°C"),
                    TelemetryReading(pid="010C", name="Engine RPM", value=820.0, unit="rpm"),
                    TelemetryReading(pid="0142", name="Control Module Voltage", value=14.12, unit="V"),
                ]
            ),
            samples=[
                TelemetrySampleInput(
                    timestamp="2026-11-28T19:29:58+00:00",
                    rpm=815.0,
                    coolant_temp_c=88.0,
                    stft=1.56,
                    ltft=-0.78,
                    map_kpa=28.0,
                    voltage_v=14.10,
                    throttle_pct=14.5,
                    raw_json={"sample": 1},
                ),
                TelemetrySampleInput(
                    timestamp="2026-11-28T19:30:00+00:00",
                    rpm=820.0,
                    coolant_temp_c=89.0,
                    stft=2.34,
                    ltft=-0.78,
                    map_kpa=27.0,
                    voltage_v=14.12,
                    throttle_pct=14.9,
                    raw_json={"sample": 2},
                ),
            ],
            dtcs=MultiECUDiagnosticReport(
                total_dtcs=1,
                ecu_results=[
                    ECUScanResult(
                        ecu_key="hvac",
                        ecu_name="Climate / Heater (HVAC)",
                        tx_header="7C4",
                        rx_header="7CC",
                        dtcs=[
                            DiagnosticTroubleCode(
                                code="B1423",
                                raw_bytes="94 23",
                                category="Body",
                                state="confirmed",
                                description="Open in Pressure Sensor Circuit / Abnormal Refrigerant Pressure (A/C Amplifier)",
                            )
                        ],
                    )
                ],
            ),
            notes="Test su strada caldo",
        )

        saved = await storage.save_synced_session(payload)
        assert saved.id == 1
        assert saved.odometer_km == 129750
        assert saved.source == "ble"
        assert saved.dtc_count == 1
        assert saved.sample_count == 2
        assert saved.coolant_temp_c == 89.0
        assert saved.voltage_v == 14.12
        assert saved.ltft == -0.78
        assert len(saved.samples) == 2
        assert saved.dtcs[0].code == "B1423"

        sessions = await storage.list_sessions()
        assert len(sessions) == 1
        assert sessions[0].id == saved.id

        latest = await storage.get_latest_session(source="ble")
        assert latest is not None
        assert latest.id == saved.id
    finally:
        storage.close()


@pytest.mark.asyncio
async def test_fastapi_endpoints_auth_sync_and_openrouter_mock(tmp_path: Path) -> None:
    db_file = tmp_path / "api_yaris.db"
    captured_requests: list[dict] = []

    def mock_openrouter_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == OPENROUTER_URL
        assert request.headers["Authorization"] == "Bearer test-or-key"
        assert request.headers["HTTP-Referer"] == "https://yaris.37-27-13-233.sslip.io"
        assert request.headers["X-Title"] == "YarisOBD"
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(body)
        return httpx.Response(
            200,
            json={
                "id": "gen-123",
                "model": "anthropic/claude-3.5-haiku",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Motore 1KR-FE in ottimo stato: refrigerante 90 °C e tensione 14.18 V nella norma. Il DTC B1423 riguarda il circuito pressione A/C R134a (officina).",
                        }
                    }
                ],
            },
        )

    app = create_app(
        db_path=str(db_file),
        api_key="super-secret-yaris-key",
        mock_mode=True,
        openrouter_api_key="test-or-key",
        openrouter_model="anthropic/claude-3.5-haiku",
        openrouter_transport=httpx.MockTransport(mock_openrouter_handler),
    )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Public /health
            health = await client.get("/health")
            assert health.status_code == 200
            h_data = health.json()
            assert h_data["status"] == "ok"
            assert h_data["mode"] == "mock"
            assert h_data["db_ok"] is True

            # 2. Protected route without or with wrong X-API-Key
            unauth = await client.get("/api/obd/telemetry")
            assert unauth.status_code == 401
            bad_auth = await client.get("/api/obd/telemetry", headers={"X-API-Key": "wrong"})
            assert bad_auth.status_code == 401

            headers = {"X-API-Key": "super-secret-yaris-key"}

            # 3. Initial mock OBD endpoints
            status_res = await client.get("/api/obd/status", headers=headers)
            assert status_res.status_code == 200
            assert status_res.json()["data_source"] == "mock"

            tel_res = await client.get("/api/obd/telemetry", headers=headers)
            assert tel_res.status_code == 200
            assert any(r["pid"] == "0105" and r["value"] == 55 for r in tel_res.json()["readings"])

            dtcs_res = await client.get("/api/obd/dtcs", headers=headers)
            assert dtcs_res.status_code == 200
            assert dtcs_res.json()["total_dtcs"] == 1

            readiness_res = await client.get("/api/obd/readiness", headers=headers)
            assert readiness_res.status_code == 200
            assert readiness_res.json()["mil_on"] is False

            hvac_res = await client.get("/api/obd/hvac", headers=headers)
            assert hvac_res.status_code == 200
            assert hvac_res.json()["dtcs"][0]["code"] == "B1423"

            ff_res = await client.get("/api/obd/freeze-frame", headers=headers)
            assert ff_res.status_code == 200
            assert ff_res.json()["dtc_code"] is None

            ecu_res = await client.get("/api/obd/ecu-info", headers=headers)
            assert ecu_res.status_code == 200
            assert ecu_res.json()["calibration_id"] == "30DA4100"
            assert ecu_res.json()["cvn"] == "0F0D1224"

            # 4. Sync a real BLE session from iPhone app
            sync_payload = {
                "timestamp": "2026-11-28T20:00:00+00:00",
                "odometer_km": 129810,
                "source": "ble",
                "telemetry": {
                    "readings": [
                        {"pid": "0105", "name": "Engine Coolant Temperature", "value": 90, "unit": "°C", "status": "ok"},
                        {"pid": "010C", "name": "Engine RPM", "value": 780.0, "unit": "rpm", "status": "ok"},
                        {"pid": "0142", "name": "Control Module Voltage", "value": 14.18, "unit": "V", "status": "ok"},
                        {"pid": "0107", "name": "Long Term Fuel Trim (LTFT Bank 1)", "value": -1.56, "unit": "%", "status": "ok"},
                    ],
                    "summary_notes": ["Motore a regime termico sano"],
                },
                "dtcs": {
                    "total_dtcs": 1,
                    "ecu_results": [
                        {
                            "ecu_key": "hvac",
                            "ecu_name": "Climate / Heater (HVAC)",
                            "tx_header": "7C4",
                            "rx_header": "7CC",
                            "dtcs": [
                                {
                                    "code": "B1423",
                                    "raw_bytes": "94 23",
                                    "category": "Body",
                                    "state": "confirmed",
                                    "description": "Open in Pressure Sensor Circuit / Abnormal Refrigerant Pressure",
                                }
                            ],
                        }
                    ],
                },
                "ecu_info": {
                    "calibration_id": "30DA4100",
                    "cvn": "0F0D1224",
                    "ecu_name": "ECM-EngineControl",
                },
                "notes": "Giro serale post-riscaldamento",
            }
            sync_res = await client.post("/api/sessions/sync", json=sync_payload, headers=headers)
            assert sync_res.status_code == 201
            synced = sync_res.json()
            assert synced["id"] == 1
            assert synced["coolant_temp_c"] == 90.0
            assert synced["ecu_info"]["calibration_id"] == "30DA4100"

            ecu_cached = (await client.get("/api/obd/ecu-info", headers=headers)).json()
            assert ecu_cached["calibration_id"] == "30DA4100"

            # /health now reflects sync mode
            health_after = (await client.get("/health")).json()
            assert health_after["mode"] == "sync"
            assert health_after["latest_sync_at"] == "2026-11-28T20:00:00+00:00"

            # /api/obd/telemetry now serves the latest real BLE snapshot (and ?source=mock still works)
            live_after = (await client.get("/api/obd/telemetry", headers=headers)).json()
            assert any(r["pid"] == "0105" and r["value"] == 90 for r in live_after["readings"])
            mock_forced = (await client.get("/api/obd/telemetry?source=mock", headers=headers)).json()
            assert any(r["pid"] == "0105" and r["value"] == 55 for r in mock_forced["readings"])

            # /api/sessions & /api/sessions/{id}
            sess_list = (await client.get("/api/sessions", headers=headers)).json()
            assert len(sess_list) == 1
            sess_detail = (await client.get("/api/sessions/1", headers=headers)).json()
            assert sess_detail["odometer_km"] == 129810

            # /api/maintenance/log-entry
            log_res = await client.post(
                "/api/maintenance/log-entry",
                json={"odometer_km": 129810, "session_id": 1, "note": "Controllo serale"},
                headers=headers,
            )
            assert log_res.status_code == 200
            md_row = log_res.json()["markdown_row"]
            assert "| 2026-11-28 | 129.810 km |" in md_row
            assert "B1423" in md_row
            assert "Coolant 90 °C" in md_row

            # 5. /api/ai/analyze (mocked OpenRouter)
            ai_res = await client.post(
                "/api/ai/analyze",
                json={"prompt": "Analizza lo stato del motore e il DTC B1423"},
                headers=headers,
            )
            assert ai_res.status_code == 200
            ai_data = ai_res.json()
            assert ai_data["model"] == "anthropic/claude-3.5-haiku"
            assert "1KR-FE" in ai_data["response"]
            assert len(captured_requests) == 1
            assert captured_requests[0]["model"] == "anthropic/claude-3.5-haiku"
            assert captured_requests[0]["messages"][0]["content"] == YARIS_SYSTEM_PROMPT
            assert "129810 km" in captured_requests[0]["messages"][1]["content"]
            assert "B1423" in captured_requests[0]["messages"][1]["content"]

            # 6. Sync a second session and compare with session #1 via compare_session_id
            sync2 = dict(sync_payload)
            sync2["timestamp"] = "2026-11-29T10:00:00+00:00"
            sync2["odometer_km"] = 129950
            sync2["notes"] = "Dopo cambio olio"
            sync2_res = await client.post("/api/sessions/sync", json=sync2, headers=headers)
            assert sync2_res.status_code == 201
            assert sync2_res.json()["id"] == 2

            cmp_res = await client.post(
                "/api/ai/analyze",
                json={
                    "prompt": "Confronta queste due sessioni",
                    "session_id": 2,
                    "compare_session_id": 1,
                },
                headers=headers,
            )
            assert cmp_res.status_code == 200
            cmp_msg = captured_requests[1]["messages"][1]["content"]
            assert "Sessione Principale / Attuale — Sessione #2" in cmp_msg
            assert "Sessione di Confronto (Storica) — Sessione #1" in cmp_msg
            assert "129950 km" in cmp_msg
            assert "129810 km" in cmp_msg

    # Verify SQLite ai_analyses table persisted the interaction
    conn = sqlite3.connect(str(db_file))
    rows = conn.execute("SELECT prompt, response, model FROM ai_analyses").fetchall()
    conn.close()
    assert len(rows) == 2
    assert rows[0][2] == "anthropic/claude-3.5-haiku"


@pytest.mark.asyncio
async def test_api_edge_cases_and_error_mappings(tmp_path: Path) -> None:
    db_file = tmp_path / "edge_yaris.db"

    # 1. Placeholder / unconfigured API key returns 503
    unconfigured_app = create_app(
        db_path=str(db_file),
        api_key="REPLACE_WITH_RANDOM_API_KEY",
        mock_mode=True,
    )
    async with unconfigured_app.router.lifespan_context(unconfigured_app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=unconfigured_app), base_url="http://testserver"
        ) as client:
            res = await client.get("/api/obd/status", headers={"X-API-Key": "REPLACE_WITH_RANDOM_API_KEY"})
            assert res.status_code == 503

    # 2. Non-ASCII X-API-Key returns 401 (never 500), malformed OpenRouter JSON returns 502,
    #    synthesized sample uses flat string raw_json, and markdown pipe is sanitized
    def bad_openrouter_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>gateway error</html>")

    app = create_app(
        db_path=str(db_file),
        api_key="valid-key",
        mock_mode=True,
        openrouter_api_key="test-or-key",
        openrouter_transport=httpx.MockTransport(bad_openrouter_handler),
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            non_ascii = await client.get(
                "/api/obd/status",
                headers=[(b"x-api-key", "chiave-è-non-ascii".encode("latin-1"))],
            )
            assert non_ascii.status_code == 401

            headers = {"X-API-Key": "valid-key"}
            sync_res = await client.post(
                "/api/sessions/sync",
                json={
                    "source": "ble",
                    "odometer_km": 129900,
                    "telemetry": {
                        "ecu_header": "7E8",
                        "readings": [{"pid": "0105", "name": "Coolant", "value": 88, "unit": "°C"}],
                    },
                },
                headers=headers,
            )
            assert sync_res.status_code == 201
            samples = sync_res.json()["samples"]
            assert len(samples) == 1
            assert samples[0]["raw_json"] == {"ecu": "7E8"}

            # 404 on unknown session
            assert (await client.get("/api/sessions/999", headers=headers)).status_code == 404

            # 422 on blank prompt and negative odometer
            assert (await client.post("/api/ai/analyze", json={"prompt": "   "}, headers=headers)).status_code == 422
            assert (
                await client.post(
                    "/api/maintenance/log-entry", json={"odometer_km": -5}, headers=headers
                )
            ).status_code == 422

            # Markdown pipe sanitization
            log_res = await client.post(
                "/api/maintenance/log-entry",
                json={"odometer_km": 129900, "session_id": 1, "note": "Test | pipe\nline2"},
                headers=headers,
            )
            assert log_res.status_code == 200
            assert "Test / pipe line2" in log_res.json()["markdown_row"]

            # 502 on malformed OpenRouter JSON
            ai_err = await client.post(
                "/api/ai/analyze", json={"prompt": "Come sta la Yaris?"}, headers=headers
            )
            assert ai_err.status_code == 502


@pytest.mark.asyncio
async def test_collect_freeze_frame_with_active_dtc() -> None:
    class FreezeFrameMock(MockELM327Transport):
        def _handle_ecm_command(self, cmd: str) -> str:
            if cmd == "020200":
                return self._format_single_frame("7E8", [0x42, 0x02, 0x00, 0x01, 0x71])
            if cmd == "020500":
                return self._format_single_frame("7E8", [0x42, 0x05, 0x00, 0x82])
            if cmd == "020C00":
                return self._format_single_frame("7E8", [0x42, 0x0C, 0x00, 0x0D, 0x6C])
            return super()._handle_ecm_command(cmd)

    t = FreezeFrameMock()
    await t.connect()
    ff = await collect_freeze_frame(t)
    assert ff.dtc_code == "P0171"
    by_pid = {r.pid: r for r in ff.readings}
    assert by_pid["0205"].value == 90
    assert by_pid["020C"].value == 859.0

@pytest.mark.asyncio
async def test_error_log_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """WARNING+ records reach the rotating file, survive quoting, and are served newest-first."""
    log_dir = tmp_path / "logs"
    monkeypatch.setenv("YARIS_LOG_DIR", str(log_dir))

    app = create_app(db_path=str(tmp_path / "logs.db"), api_key="log-key", mock_mode=True)
    headers = {"X-API-Key": "log-key"}
    storage_logger = logging.getLogger("yaris_obd_mcp.storage")

    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                # 1. No log file yet -> empty list, never a 500
                empty = await client.get("/api/logs/errors", headers=headers)
                assert empty.status_code == 200
                assert empty.json() == []

                # 2. Protected endpoint
                assert (await client.get("/api/logs/errors")).status_code == 401
                assert (
                    await client.get("/api/logs/errors", headers={"X-API-Key": "wrong"})
                ).status_code == 401

                # 3. A WARNING carrying quotes and a newline stays one valid JSON line
                storage_logger.warning('DB write failed: "quota" 100%\nsecond row')

                # 4. The unhandled-exception path logs through the same JSON formatter.
                #    Driven through a real route so ServerErrorMiddleware is exercised
                #    (test_unhandled_exception_serves_500_and_logs asserts the response).
                @app.get("/__log_probe")
                async def _log_probe() -> None:
                    raise RuntimeError('boom "quoted"')

                boom_client = httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                    base_url="http://testserver",
                )
                async with boom_client as bc:
                    assert (await bc.get("/__log_probe")).status_code == 500

                res = await client.get("/api/logs/errors?limit=50", headers=headers)
                assert res.status_code == 200
                entries = res.json()
                assert len(entries) >= 2

                # newest first: the ERROR from the exception handler leads
                assert entries[0]["level"] == "ERROR"
                assert entries[0]["logger"] == "yaris_obd_mcp.api"
                assert "RuntimeError" in entries[0]["msg"]
                assert 'boom "quoted"' in entries[0]["msg"]

                storage_entries = [e for e in entries if e["logger"] == "yaris_obd_mcp.storage"]
                assert storage_entries, "WARNING from the storage logger is missing"
                warning_entry = storage_entries[0]
                assert warning_entry["level"] == "WARNING"
                assert '"quota" 100%' in warning_entry["msg"]
                assert "\n" in warning_entry["msg"]

                # 4b. A lone surrogate cannot be UTF-8 encoded; the record must
                #     still land in the file instead of being dropped with a
                #     "--- Logging error ---" traceback.
                storage_logger.warning("bad bytes \ud800 tail")

                # 5. limit is honoured
                limited = await client.get("/api/logs/errors?limit=1", headers=headers)
                assert limited.status_code == 200
                assert len(limited.json()) == 1
                assert limited.json()[0]["level"] == "WARNING"
                assert "tail" in limited.json()[0]["msg"]

                surrogate = await client.get("/api/logs/errors?limit=50", headers=headers)
                assert any("tail" in e["msg"] for e in surrogate.json()), (
                    "a lone surrogate must be replaced, not drop the record"
                )

                # 6. Out-of-range limit is rejected by validation
                assert (await client.get("/api/logs/errors?limit=0", headers=headers)).status_code == 422

                # 7. Rotated backups are read too, oldest file first in the tail
                rotated = log_dir / "error.log.1"
                rotated.write_text(
                    '{"ts":"2026-01-01T00:00:00","level":"ERROR","logger":"yaris_obd_mcp.rotated","msg":"old"}\n',
                    encoding="utf-8",
                )
                rotated_res = await client.get("/api/logs/errors?limit=50", headers=headers)
                assert rotated_res.status_code == 200
                assert rotated_res.json()[-1]["logger"] == "yaris_obd_mcp.rotated"
    finally:
        _detach_file_logging()


@pytest.mark.asyncio
async def test_unhandled_exception_serves_500_and_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A route raising an unhandled error answers 500 with the Italian body and logs once."""
    monkeypatch.setenv("YARIS_LOG_DIR", str(tmp_path / "logs"))
    app = create_app(db_path=str(tmp_path / "boom.db"), api_key="k", mock_mode=True)

    @app.get("/__boom")
    async def _boom() -> None:
        raise RuntimeError("kaboom from route")

    @app.get("/__http409")
    async def _conflict() -> None:
        raise HTTPException(status_code=409, detail="conflict stays")

    try:
        async with app.router.lifespan_context(app):
            # raise_app_exceptions=False mirrors a real server: Starlette re-raises
            # after the handler writes the response, so the client sees the 500.
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                boom = await client.get("/__boom")
                assert boom.status_code == 500
                assert boom.json() == {"detail": "Errore interno del server."}

                # HTTPException is handled by ExceptionMiddleware, never by the
                # Exception handler, so its status and detail must survive intact.
                conflict = await client.get("/__http409")
                assert conflict.status_code == 409
                assert conflict.json() == {"detail": "conflict stays"}

                # The connection still works after the re-raise.
                assert (await client.get("/health")).status_code == 200

                logs = await client.get("/api/logs/errors?limit=10", headers={"X-API-Key": "k"})
                assert logs.status_code == 200
                entries = logs.json()
                assert len(entries) == 1, "only the unhandled error is logged"
                assert entries[0]["level"] == "ERROR"
                assert entries[0]["msg"].startswith("Unhandled RuntimeError on /__boom")
                assert "kaboom from route" in entries[0]["msg"]
                assert "Traceback" in entries[0]["msg"], "traceback is preserved inside msg"
    finally:
        _detach_file_logging()


@pytest.mark.asyncio
async def test_error_log_limit_survives_malformed_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Malformed lines are skipped, not counted against the caller's limit."""
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True)
    monkeypatch.setenv("YARIS_LOG_DIR", str(log_dir))

    good = '{"ts": "2026-01-01T00:00:0%d", "level": "ERROR", "logger": "g", "msg": "n%d"}'
    lines = [
        (good % (0, 0)),
        "not json at all",
        (good % (1, 1)),
        '{"ts": 5, "level": "ERROR"}',
        (good % (2, 2)),
    ]
    (log_dir / "error.log").write_text("\n".join(lines) + "\n", encoding="utf-8")

    app = create_app(db_path=str(tmp_path / "limit.db"), api_key="k", mock_mode=True)
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                res = await client.get("/api/logs/errors?limit=3", headers={"X-API-Key": "k"})
                assert res.status_code == 200
                msgs = [e["msg"] for e in res.json()]
                assert msgs == ["n2", "n1", "n0"], f"expected newest-first, got {msgs}"
    finally:
        _detach_file_logging()

