"""SQLite persistence layer for Yaris XP130 OBD sessions, telemetry, DTCs, and AI analyses."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from yaris_obd_mcp.models import (
    AIAnalyzeResponse,
    DTCSnapshotItem,
    ECUInfo,
    FreezeFrameReport,
    HVACDiagnosticsReport,
    MultiECUDiagnosticReport,
    ReadinessReport,
    SessionDetailRecord,
    SessionSummaryRecord,
    SessionSyncPayload,
    TelemetrySampleInput,
    TelemetrySampleRecord,
    TelemetrySnapshot,
)

logger = logging.getLogger(__name__)


def default_db_path() -> Path:
    """Resolve SQLite database path from YARIS_DB_PATH or production/local default."""
    env_path = os.getenv("YARIS_DB_PATH", "").strip()
    if env_path:
        return Path(env_path)
    prod_dir = Path("/opt/yaris-obd-mcp")
    if prod_dir.exists():
        return prod_dir / "data" / "yaris_obd.db"
    return Path.cwd() / "data" / "yaris_obd.db"


def utc_now_iso() -> str:
    """Return ISO-8601 UTC timestamp with seconds precision."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _extract_reading_value(snapshot: TelemetrySnapshot | None, pid: str) -> float | None:
    if snapshot is None:
        return None
    for reading in snapshot.readings:
        if reading.pid.upper() == pid.upper() and isinstance(reading.value, (int, float)):
            return float(reading.value)
    return None


class YarisStorage:
    """Thread-safe SQLite repository with async wrappers for FastAPI & MCP."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else default_db_path()
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._conn = conn
        return self._conn

    def init_db(self) -> None:
        """Create schema tables and indexes if they do not exist."""
        with self._lock:
            conn = self._connect()
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    odometer_km INTEGER,
                    source TEXT NOT NULL,
                    summary_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS telemetry_samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    timestamp TEXT NOT NULL,
                    rpm REAL,
                    coolant_temp_c REAL,
                    stft REAL,
                    ltft REAL,
                    map_kpa REAL,
                    voltage_v REAL,
                    throttle_pct REAL,
                    raw_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dtc_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    timestamp TEXT NOT NULL,
                    ecu TEXT NOT NULL,
                    code TEXT NOT NULL,
                    status TEXT NOT NULL,
                    description TEXT NOT NULL,
                    raw_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS ai_analyses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER REFERENCES sessions(id) ON DELETE SET NULL,
                    timestamp TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    response TEXT NOT NULL,
                    model TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_sessions_ts ON sessions(timestamp DESC);
                CREATE INDEX IF NOT EXISTS idx_samples_session ON telemetry_samples(session_id);
                CREATE INDEX IF NOT EXISTS idx_dtcs_session ON dtc_snapshots(session_id);
                CREATE INDEX IF NOT EXISTS idx_ai_ts ON ai_analyses(timestamp DESC);
                """
            )
            self._migrate_sessions(conn)
            self._migrate_ai_analyses(conn)
            conn.commit()

    @staticmethod
    def _migrate_sessions(conn: sqlite3.Connection) -> None:
        """Add `client_session_uuid` column and unique partial index on `sessions` (idempotent)."""
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()}
        if "client_session_uuid" not in existing:
            conn.execute("ALTER TABLE sessions ADD COLUMN client_session_uuid TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_client_uuid "
            "ON sessions(client_session_uuid) WHERE client_session_uuid IS NOT NULL"
        )

    @staticmethod
    def _migrate_ai_analyses(conn: sqlite3.Connection) -> None:
        """Add columns introduced after the first release (idempotent, keeps old rows)."""
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(ai_analyses)").fetchall()}
        wanted = {
            "kind": "TEXT NOT NULL DEFAULT 'analyze'",
            "status": "TEXT NOT NULL DEFAULT 'ok'",
            "error": "TEXT",
            "client_session_uuid": "TEXT",
        }
        for column, ddl in wanted.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE ai_analyses ADD COLUMN {column} {ddl}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_status ON ai_analyses(status, timestamp DESC)")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def health_check_sync(self) -> bool:
        with self._lock:
            conn = self._connect()
            row = conn.execute("SELECT 1").fetchone()
            return row is not None and row[0] == 1

    def save_synced_session_sync(self, payload: SessionSyncPayload) -> SessionDetailRecord:
        """Persist a synced diagnostic session, its telemetry samples, and DTC snapshots.

        When `client_session_uuid` is supplied, retries with the same UUID return
        the already-stored session instead of creating duplicate rows.
        """
        ts = payload.timestamp or utc_now_iso()
        client_uuid = (
            payload.client_session_uuid.strip() if payload.client_session_uuid else None
        ) or None

        if client_uuid is not None:
            with self._lock:
                conn = self._connect()
                existing_row = conn.execute(
                    "SELECT id FROM sessions WHERE client_session_uuid = ?",
                    (client_uuid,),
                ).fetchone()
            if existing_row is not None:
                detail = self.get_session_sync(int(existing_row["id"]))
                assert detail is not None
                return detail

        samples_to_save = list(payload.samples)
        if not samples_to_save and payload.telemetry is not None:
            samples_to_save.append(
                TelemetrySampleInput(
                    timestamp=ts,
                    rpm=_extract_reading_value(payload.telemetry, "010C"),
                    coolant_temp_c=_extract_reading_value(payload.telemetry, "0105"),
                    stft=_extract_reading_value(payload.telemetry, "0106"),
                    ltft=_extract_reading_value(payload.telemetry, "0107"),
                    map_kpa=_extract_reading_value(payload.telemetry, "010B"),
                    voltage_v=_extract_reading_value(payload.telemetry, "0142"),
                    throttle_pct=_extract_reading_value(payload.telemetry, "0111"),
                    raw_json={"ecu": payload.telemetry.ecu_header},
                )
            )

        dtc_rows: list[DTCSnapshotItem] = []
        if payload.dtcs is not None:
            for ecu_res in payload.dtcs.ecu_results:
                for dtc in ecu_res.dtcs:
                    dtc_rows.append(
                        DTCSnapshotItem(
                            ecu=ecu_res.ecu_name,
                            code=dtc.code,
                            status=dtc.state,
                            description=dtc.description,
                            raw_json=dtc.model_dump(),
                        )
                    )
        elif payload.hvac is not None:
            for dtc in payload.hvac.dtcs:
                dtc_rows.append(
                    DTCSnapshotItem(
                        ecu=payload.hvac.ecu_name,
                        code=dtc.code,
                        status=dtc.state,
                        description=dtc.description,
                        raw_json=dtc.model_dump(),
                    )
                )

        last_sample = samples_to_save[-1] if samples_to_save else None
        coolant = (
            last_sample.coolant_temp_c
            if last_sample and last_sample.coolant_temp_c is not None
            else _extract_reading_value(payload.telemetry, "0105")
        )
        voltage = (
            last_sample.voltage_v
            if last_sample and last_sample.voltage_v is not None
            else _extract_reading_value(payload.telemetry, "0142")
        )
        ltft = (
            last_sample.ltft
            if last_sample and last_sample.ltft is not None
            else _extract_reading_value(payload.telemetry, "0107")
        )

        summary_blob: dict[str, Any] = {
            "dtc_count": len(dtc_rows),
            "sample_count": len(samples_to_save),
            "coolant_temp_c": coolant,
            "voltage_v": voltage,
            "ltft": ltft,
            "notes": payload.notes,
            "telemetry_snapshot": payload.telemetry.model_dump() if payload.telemetry else None,
            "multi_ecu_report": payload.dtcs.model_dump() if payload.dtcs else None,
            "readiness_report": payload.readiness.model_dump() if payload.readiness else None,
            "hvac_report": payload.hvac.model_dump() if payload.hvac else None,
            "freeze_frame_report": payload.freeze_frame.model_dump() if payload.freeze_frame else None,
            "ecu_info": payload.ecu_info.model_dump() if payload.ecu_info else None,
        }

        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    INSERT INTO sessions (timestamp, odometer_km, source, summary_json, client_session_uuid)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        ts,
                        payload.odometer_km,
                        payload.source,
                        json.dumps(summary_blob, ensure_ascii=False),
                        client_uuid,
                    ),
                )
                session_id = int(cur.lastrowid)

                for sample in samples_to_save:
                    conn.execute(
                        """
                        INSERT INTO telemetry_samples (
                            session_id, timestamp, rpm, coolant_temp_c, stft, ltft,
                            map_kpa, voltage_v, throttle_pct, raw_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            session_id,
                            sample.timestamp,
                            sample.rpm,
                            sample.coolant_temp_c,
                            sample.stft,
                            sample.ltft,
                            sample.map_kpa,
                            sample.voltage_v,
                            sample.throttle_pct,
                            json.dumps(sample.raw_json, ensure_ascii=False),
                        ),
                    )

                for dtc in dtc_rows:
                    conn.execute(
                        """
                        INSERT INTO dtc_snapshots (
                            session_id, timestamp, ecu, code, status, description, raw_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            session_id,
                            ts,
                            dtc.ecu,
                            dtc.code,
                            dtc.status,
                            dtc.description,
                            json.dumps(dtc.raw_json, ensure_ascii=False),
                        ),
                    )

                conn.commit()
            except sqlite3.IntegrityError:
                conn.rollback()
                if client_uuid is not None:
                    existing_row = conn.execute(
                        "SELECT id FROM sessions WHERE client_session_uuid = ?",
                        (client_uuid,),
                    ).fetchone()
                    if existing_row is not None:
                        detail = self.get_session_sync(int(existing_row["id"]))
                        assert detail is not None
                        return detail
                raise
            except Exception:
                conn.rollback()
                logger.exception("DB write failed during save_synced_session_sync")
                raise

        detail = self.get_session_sync(session_id)
        assert detail is not None
        return detail

    def _row_to_summary(self, row: sqlite3.Row) -> SessionSummaryRecord:
        summary = json.loads(row["summary_json"])
        return SessionSummaryRecord(
            id=int(row["id"]),
            client_session_uuid=row["client_session_uuid"],
            timestamp=row["timestamp"],
            odometer_km=row["odometer_km"],
            source=row["source"],
            dtc_count=int(summary.get("dtc_count", 0)),
            sample_count=int(summary.get("sample_count", 0)),
            coolant_temp_c=summary.get("coolant_temp_c"),
            voltage_v=summary.get("voltage_v"),
            ltft=summary.get("ltft"),
            notes=summary.get("notes"),
        )

    def list_sessions_sync(self, limit: int = 50, offset: int = 0) -> list[SessionSummaryRecord]:
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                """
                SELECT id, client_session_uuid, timestamp, odometer_km, source, summary_json
                FROM sessions
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
        return [self._row_to_summary(row) for row in rows]

    def get_session_sync(self, session_id: int) -> SessionDetailRecord | None:
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT id, client_session_uuid, timestamp, odometer_km, source, summary_json FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return None

            sample_rows = conn.execute(
                """
                SELECT id, session_id, timestamp, rpm, coolant_temp_c, stft, ltft,
                       map_kpa, voltage_v, throttle_pct, raw_json
                FROM telemetry_samples
                WHERE session_id = ?
                ORDER BY id ASC
                """,
                (session_id,),
            ).fetchall()

            dtc_rows = conn.execute(
                """
                SELECT ecu, code, status, description, raw_json
                FROM dtc_snapshots
                WHERE session_id = ?
                ORDER BY id ASC
                """,
                (session_id,),
            ).fetchall()

        summary = json.loads(row["summary_json"])
        samples = [
            TelemetrySampleRecord(
                id=int(s["id"]),
                session_id=int(s["session_id"]),
                timestamp=s["timestamp"],
                rpm=s["rpm"],
                coolant_temp_c=s["coolant_temp_c"],
                stft=s["stft"],
                ltft=s["ltft"],
                map_kpa=s["map_kpa"],
                voltage_v=s["voltage_v"],
                throttle_pct=s["throttle_pct"],
                raw_json=json.loads(s["raw_json"] or "{}"),
            )
            for s in sample_rows
        ]
        dtcs = [
            DTCSnapshotItem(
                ecu=d["ecu"],
                code=d["code"],
                status=d["status"],
                description=d["description"],
                raw_json=json.loads(d["raw_json"] or "{}"),
            )
            for d in dtc_rows
        ]

        return SessionDetailRecord(
            id=int(row["id"]),
            client_session_uuid=row["client_session_uuid"],
            timestamp=row["timestamp"],
            odometer_km=row["odometer_km"],
            source=row["source"],
            dtc_count=int(summary.get("dtc_count", len(dtcs))),
            sample_count=int(summary.get("sample_count", len(samples))),
            coolant_temp_c=summary.get("coolant_temp_c"),
            voltage_v=summary.get("voltage_v"),
            ltft=summary.get("ltft"),
            notes=summary.get("notes"),
            samples=samples,
            dtcs=dtcs,
            telemetry_snapshot=(
                TelemetrySnapshot.model_validate(summary["telemetry_snapshot"])
                if summary.get("telemetry_snapshot")
                else None
            ),
            multi_ecu_report=(
                MultiECUDiagnosticReport.model_validate(summary["multi_ecu_report"])
                if summary.get("multi_ecu_report")
                else None
            ),
            readiness_report=(
                ReadinessReport.model_validate(summary["readiness_report"])
                if summary.get("readiness_report")
                else None
            ),
            hvac_report=(
                HVACDiagnosticsReport.model_validate(summary["hvac_report"])
                if summary.get("hvac_report")
                else None
            ),
            freeze_frame_report=(
                FreezeFrameReport.model_validate(summary["freeze_frame_report"])
                if summary.get("freeze_frame_report")
                else None
            ),
            ecu_info=(
                ECUInfo.model_validate(summary["ecu_info"])
                if summary.get("ecu_info")
                else None
            ),
        )

    def get_latest_sync_timestamp_sync(self, *, source: str | None = "ble") -> str | None:
        """Return timestamp of the newest session matching source without hydrating samples."""
        with self._lock:
            conn = self._connect()
            if source is not None:
                row = conn.execute(
                    "SELECT timestamp FROM sessions WHERE source = ? ORDER BY id DESC LIMIT 1",
                    (source,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT timestamp FROM sessions ORDER BY id DESC LIMIT 1"
                ).fetchone()
        return str(row["timestamp"]) if row is not None else None

    def get_latest_session_sync(
        self, *, source: str | None = "ble", required_report_key: str | None = None
    ) -> SessionDetailRecord | None:
        """Return the most recent stored session (optionally filtering by source and non-null report)."""
        clauses: list[str] = []
        params: list[Any] = []
        if source is not None:
            clauses.append("source = ?")
            params.append(source)
        if required_report_key is not None:
            if not required_report_key.replace("_", "").isalnum():
                raise ValueError(f"Invalid report key: {required_report_key!r}")
            clauses.append(f"json_extract(summary_json, '$.{required_report_key}') IS NOT NULL")

        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT id FROM sessions {where_sql} ORDER BY id DESC LIMIT 1"
        with self._lock:
            conn = self._connect()
            row = conn.execute(sql, params).fetchone()
        if row is None:
            return None
        return self.get_session_sync(int(row["id"]))

    def save_ai_analysis_sync(
        self,
        *,
        prompt: str,
        response: str,
        model: str,
        session_id: int | None = None,
        timestamp: str | None = None,
        kind: str = "analyze",
        status: str = "ok",
        error: str | None = None,
        client_session_uuid: str | None = None,
    ) -> AIAnalyzeResponse:
        """Persist one AI attempt. Failed attempts use status='error' and carry the error text."""
        ts = timestamp or utc_now_iso()
        with self._lock:
            conn = self._connect()
            cur = conn.execute(
                """
                INSERT INTO ai_analyses (
                    session_id, timestamp, prompt, response, model,
                    kind, status, error, client_session_uuid
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    ts,
                    prompt,
                    response,
                    model,
                    kind,
                    status,
                    error[:2000] if error else None,
                    client_session_uuid,
                ),
            )
            analysis_id = int(cur.lastrowid)
            conn.commit()
        return AIAnalyzeResponse(
            analysis_id=analysis_id,
            session_id=session_id,
            timestamp=ts,
            model=model,
            prompt=prompt,
            response=response,
        )

    # Metric name -> (telemetry_samples column, summary_json key, unit)
    _TREND_METRICS: dict[str, tuple[str, str, str]] = {
        "ltft": ("ltft", "ltft", "%"),
        "stft": ("stft", "stft", "%"),
        "voltage": ("voltage_v", "voltage_v", "V"),
        "coolant": ("coolant_temp_c", "coolant_temp_c", "°C"),
    }

    def get_trend_sync(
        self,
        metric: str,
        days: int = 30,
        *,
        source: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Per-session average of a metric over the last N days (oldest first).

        The average comes from stored telemetry samples; sessions without samples fall
        back to the single value kept in summary_json. Sessions with no value are skipped.
        """
        if metric not in self._TREND_METRICS:
            raise ValueError(f"Metrica non supportata: {metric!r}")
        column, summary_key, unit = self._TREND_METRICS[metric]
        cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).isoformat(timespec="seconds")
        params: list[Any] = [cutoff]
        source_sql = ""
        if source is not None:
            source_sql = " AND s.source = ?"
            params.append(source)
        # `column` / `summary_key` come from the fixed whitelist above, never from user input.
        sql = f"""
            SELECT s.id AS session_id, s.timestamp AS timestamp, s.source AS source,
                   AVG(t.{column}) AS sample_avg,
                   COUNT(t.{column}) AS sample_count,
                   json_extract(s.summary_json, '$.{summary_key}') AS summary_value
            FROM sessions s
            LEFT JOIN telemetry_samples t ON t.session_id = s.id
            WHERE s.timestamp >= ?{source_sql}
            GROUP BY s.id
            ORDER BY s.timestamp ASC, s.id ASC
        """
        with self._lock:
            conn = self._connect()
            rows = conn.execute(sql, params).fetchall()

        points: list[dict[str, Any]] = []
        for row in rows:
            value = row["sample_avg"]
            samples = int(row["sample_count"] or 0)
            if value is None:
                fallback = row["summary_value"]
                if not isinstance(fallback, (int, float)):
                    continue
                value, samples = fallback, 0
            points.append(
                {
                    "session_id": int(row["session_id"]),
                    "timestamp": row["timestamp"],
                    "source": row["source"],
                    "value": round(float(value), 3),
                    "sample_count": samples,
                }
            )
        values = [p["value"] for p in points]
        return {
            "metric": metric,
            "unit": unit,
            "days": days,
            "count": len(points),
            "min": min(values) if values else None,
            "max": max(values) if values else None,
            "avg": round(sum(values) / len(values), 3) if values else None,
            "points": points,
        }

    def get_dtc_history_sync(self, limit: int = 200) -> list[dict[str, Any]]:
        """Per DTC code: first/last time seen and the number of distinct sessions."""
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                """
                SELECT d.code AS code,
                       MIN(d.timestamp) AS first_seen,
                       MAX(d.timestamp) AS last_seen,
                       COUNT(DISTINCT d.session_id) AS sessions_count,
                       GROUP_CONCAT(DISTINCT d.ecu) AS ecus,
                       MAX(d.description) AS description
                FROM dtc_snapshots d
                GROUP BY d.code
                ORDER BY last_seen DESC, d.code ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "code": row["code"],
                "first_seen": row["first_seen"],
                "last_seen": row["last_seen"],
                "sessions_count": int(row["sessions_count"]),
                "ecus": sorted(e for e in (row["ecus"] or "").split(",") if e),
                "description": row["description"],
            }
            for row in rows
        ]

    async def init_db_async(self) -> None:
        await asyncio.to_thread(self.init_db)

    async def health_check(self) -> bool:
        return await asyncio.to_thread(self.health_check_sync)

    async def save_synced_session(self, payload: SessionSyncPayload) -> SessionDetailRecord:
        return await asyncio.to_thread(self.save_synced_session_sync, payload)

    async def list_sessions(self, limit: int = 50, offset: int = 0) -> list[SessionSummaryRecord]:
        return await asyncio.to_thread(self.list_sessions_sync, limit, offset)

    async def get_session(self, session_id: int) -> SessionDetailRecord | None:
        return await asyncio.to_thread(self.get_session_sync, session_id)

    async def get_latest_sync_timestamp(self, *, source: str | None = "ble") -> str | None:
        return await asyncio.to_thread(self.get_latest_sync_timestamp_sync, source=source)

    async def get_latest_session(
        self, *, source: str | None = "ble", required_report_key: str | None = None
    ) -> SessionDetailRecord | None:
        return await asyncio.to_thread(
            self.get_latest_session_sync,
            source=source,
            required_report_key=required_report_key,
        )

    async def save_ai_analysis(
        self,
        *,
        prompt: str,
        response: str,
        model: str,
        session_id: int | None = None,
        kind: str = "analyze",
        status: str = "ok",
        error: str | None = None,
        client_session_uuid: str | None = None,
    ) -> AIAnalyzeResponse:
        return await asyncio.to_thread(
            self.save_ai_analysis_sync,
            prompt=prompt,
            response=response,
            model=model,
            session_id=session_id,
            kind=kind,
            status=status,
            error=error,
            client_session_uuid=client_session_uuid,
        )

    async def get_trend(
        self, metric: str, days: int = 30, *, source: str | None = None
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self.get_trend_sync, metric, days, source=source)

    async def get_dtc_history(self, limit: int = 200) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.get_dtc_history_sync, limit)
