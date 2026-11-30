"""FastAPI HTTP bridge exposing Yaris XP130 OBD diagnostics, SQLite sync, and OpenRouter AI."""

from __future__ import annotations

import hmac
import json
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Literal, TypeVar

import httpx
import uvicorn
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse

from yaris_obd_mcp import __version__
from yaris_obd_mcp.ai_analyst import AIConfigurationError, AIUpstreamError, OpenRouterAnalyst
from yaris_obd_mcp.diagnostics import (
    collect_ecu_info,
    collect_freeze_frame,
    collect_hvac_diagnostics,
    collect_live_telemetry,
    collect_multi_ecu_dtcs,
    collect_readiness,
)
from yaris_obd_mcp.models import (
    AIAnalyzeRequest,
    AIAnalyzeResponse,
    AIExplainTermRequest,
    DTCHistoryItem,
    ECUInfo,
    ErrorLogEntry,
    FreezeFrameReport,
    HealthResponse,
    HVACDiagnosticsReport,
    MaintenanceLogRequest,
    MaintenanceLogResponse,
    MultiECUDiagnosticReport,
    OBDStatusResponse,
    ReadinessReport,
    SessionDetailRecord,
    SessionReviewRequest,
    SessionReviewResponse,
    SessionSummaryRecord,
    SessionSyncPayload,
    TelemetrySnapshot,
    TrendResponse,
)
from yaris_obd_mcp.rate_limit import AIRateLimiter
from yaris_obd_mcp.storage import YarisStorage, utc_now_iso
from yaris_obd_mcp.transport import ELM327Transport, TransportError, create_transport

load_dotenv()
logger = logging.getLogger("yaris_obd_mcp.api")

# ---------------------------------------------------------------------------
# Rotating file log — WARNING+ to disk, max 5 × 2 MB = 10 MB
# ---------------------------------------------------------------------------
_LOG_FILENAME = "error.log"
_LOG_BACKUPS = 5
_LOG_LOGGERS = ("yaris_obd_mcp", "uvicorn.error", "fastapi")


def _log_dir() -> Path:
    """Resolve the log directory from the environment on every call."""
    return Path(os.getenv("YARIS_LOG_DIR", "/opt/yaris-obd-mcp/logs"))


class _JsonLineFormatter(logging.Formatter):
    """Render one log record as a single valid JSON line.

    The message is JSON-encoded as a string, so quotes, newlines and nested
    JSON payloads never break the line and never land in a non-string field.
    """

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        if record.exc_info:
            message = message + chr(10) + self.formatException(record.exc_info)
        # Lone surrogates (surrogateescape decoding of bad bytes) are not encodable
        # to UTF-8 and would make the handler drop the whole record with a
        # "--- Logging error ---" traceback on stderr. Replace them instead.
        message = message.encode("utf-8", "replace").decode("utf-8")
        return json.dumps(
            {
                "ts": datetime.fromtimestamp(record.created).strftime("%Y-%m-%dT%H:%M:%S"),
                "level": record.levelname,
                "logger": record.name,
                "msg": message,
            },
            ensure_ascii=False,
        )


def _setup_file_logging() -> None:
    """Attach the rotating JSON-line handler to every configured logger.

    Reuses an already-created handler for this file and re-attaches it to any
    logger that lost it, because `uvicorn.Config()` runs `dictConfig`, which
    strips every existing handler from `uvicorn.error` after module import.
    Calling this again after uvicorn reconfigures logging heals that state.
    """
    log_dir = _log_dir()
    target = (log_dir / _LOG_FILENAME).resolve()

    handler: logging.Handler | None = None
    for name in _LOG_LOGGERS:
        for existing in logging.getLogger(name).handlers:
            attached = Path(getattr(existing, "baseFilename", "") or "").resolve()
            if attached == target:
                handler = existing
                break
        if handler is not None:
            break

    if handler is None:
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                target,
                maxBytes=2 * 1024 * 1024,  # 2 MB per file
                backupCount=_LOG_BACKUPS,  # error.log + .1 … .5 → 6 files, 12 MB max
                encoding="utf-8",
            )
        except OSError as exc:
            # Non-fatal: without a writable dir the API still serves, only /api/logs/errors stays empty
            logging.getLogger("yaris_obd_mcp.api").warning(
                "Could not create file log handler in %s: %s", log_dir, exc
            )
            return
        handler.setLevel(logging.WARNING)
        handler.setFormatter(_JsonLineFormatter())
        handler._yaris_rotating = True  # type: ignore[attr-defined]

    for name in _LOG_LOGGERS:
        lg = logging.getLogger(name)
        if handler not in lg.handlers:
            lg.addHandler(handler)


def _detach_file_logging() -> None:
    """Remove and close every handler this module attached (tests, shutdown)."""
    for name in _LOG_LOGGERS:
        lg = logging.getLogger(name)
        for handler in list(lg.handlers):
            if isinstance(handler, RotatingFileHandler) and getattr(
                handler, "_yaris_rotating", False
            ):
                lg.removeHandler(handler)
                handler.close()


def _tail_log_lines(limit: int) -> list[str]:
    """Return the last N non-empty lines across error.log and its rotations."""
    log_dir = _log_dir()
    paths = [log_dir / _LOG_FILENAME]
    paths += [log_dir / (_LOG_FILENAME + "." + str(i)) for i in range(1, _LOG_BACKUPS + 1)]

    lines: list[str] = []
    for path in paths:  # newest file first → prepend older content in front
        if not path.exists():
            continue
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()] + lines
    return lines[-limit:]


_T = TypeVar("_T")


@dataclass
class APIState:
    storage: YarisStorage
    transport: ELM327Transport
    analyst: OpenRouterAnalyst
    transport_mode: Literal["ble", "mock"]
    api_key: str
    ai_limiter: AIRateLimiter


def _resolve_api_key(explicit_key: str | None) -> str:
    raw = explicit_key if explicit_key is not None else os.getenv("YARIS_API_KEY", "")
    key = raw.strip()
    if not key or key.startswith("REPLACE_WITH"):
        return ""
    return key


_LOOPBACK_PEERS = {"127.0.0.1", "::1", "localhost"}


def _client_ip(request: Request) -> str:
    """Best-effort client IP for rate limiting.

    uvicorn already rewrites `request.client` from X-Forwarded-For when the peer is
    127.0.0.1 (Caddy). If the peer is still loopback and the header is present, use
    its rightmost entry, the one appended by our own trusted reverse proxy.
    """
    peer = request.client.host if request.client else "unknown"
    if peer in _LOOPBACK_PEERS:
        forwarded = request.headers.get("x-forwarded-for", "")
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return peer


def _sanitize_markdown_cell(text: str) -> str:
    return text.replace("|", "/").replace("\r", " ").replace("\n", " ").strip()


def _format_maintenance_markdown(
    *,
    odometer_km: int,
    session: SessionDetailRecord | None,
    note: str | None,
) -> str:
    date_str = datetime.now().strftime("%Y-%m-%d")
    if session is not None and len(session.timestamp) >= 10:
        date_str = session.timestamp[:10]

    parts: list[str] = []
    if session is not None:
        if session.coolant_temp_c is not None:
            parts.append(f"Coolant {session.coolant_temp_c:.0f} °C")
        if session.voltage_v is not None:
            parts.append(f"Batt/Alt {session.voltage_v:.2f} V")
        if session.ltft is not None:
            parts.append(f"LTFT {session.ltft:+.2f}%")
        if session.dtcs:
            dtc_codes = ", ".join(f"{d.code} ({d.ecu})" for d in session.dtcs)
            parts.append(f"DTC: {dtc_codes}")
        else:
            parts.append("0 DTC attivi")
        parts.append(f"Sessione #{session.id} [{session.source}]")

    if note and note.strip():
        parts.append(_sanitize_markdown_cell(note))

    detail_str = "; ".join(parts) if parts else "Check OBD di routine"
    km_fmt = f"{odometer_km:,}".replace(",", ".")
    return f"| {date_str} | {km_fmt} km | Diagnosi OBD (YarisOBD) | {detail_str} |"


def create_app(
    *,
    db_path: str | None = None,
    api_key: str | None = None,
    mock_mode: bool | None = None,
    openrouter_api_key: str | None = None,
    openrouter_model: str | None = None,
    openrouter_transport: httpx.AsyncBaseTransport | None = None,
    openrouter_retry_backoff: float | None = None,
    ai_rate_per_hour: int | None = None,
    ai_daily_cap: int | None = None,
) -> FastAPI:
    """Build and configure the FastAPI application."""
    _setup_file_logging()

    resolved_mode: Literal["ble", "mock"] = (
        "mock"
        if (
            mock_mode is True
            or (
                mock_mode is None
                and os.getenv("YARIS_OBD_MOCK", "0").lower() in ("1", "true", "yes")
            )
        )
        else "ble"
    )
    resolved_api_key = _resolve_api_key(api_key)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        storage = YarisStorage(db_path=db_path)
        await storage.init_db_async()

        transport = create_transport(mode=resolved_mode)
        if resolved_mode == "mock":
            await transport.connect()

        analyst = OpenRouterAnalyst(
            api_key=openrouter_api_key,
            model=openrouter_model,
            transport=openrouter_transport,
            retry_backoff=openrouter_retry_backoff if openrouter_retry_backoff is not None else 1.0,
        )
        app.state.yaris = APIState(
            storage=storage,
            transport=transport,
            analyst=analyst,
            transport_mode=resolved_mode,
            api_key=resolved_api_key,
            ai_limiter=AIRateLimiter(per_hour=ai_rate_per_hour, daily_cap=ai_daily_cap),
        )
        try:
            yield
        finally:
            await transport.disconnect()
            storage.close()

    app = FastAPI(
        title="YarisOBD API",
        description="HTTP REST API + SQLite Sync + OpenRouter Claude Haiku for Toyota Yaris XP130 (1KR-FE)",
        version=__version__,
        lifespan=lifespan,
    )

    # -------------------------------------------------------------------------
    # Global exception handler: log every unhandled 5xx to the rotating file
    # -------------------------------------------------------------------------
    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.error(
            "Unhandled %s on %s: %s",
            type(exc).__name__,
            str(request.url.path),
            str(exc)[:500],
            exc_info=exc,
        )
        return JSONResponse(
            status_code=500,
            content={"detail": "Errore interno del server."},
        )

    def get_state() -> APIState:
        return app.state.yaris

    async def require_api_key(
        x_api_key: str | None = Header(default=None, alias="X-API-Key"),
        state: APIState = Depends(get_state),
    ) -> None:
        if not state.api_key:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="YARIS_API_KEY non configurata sul server.",
            )
        if not x_api_key or not hmac.compare_digest(
            x_api_key.encode("utf-8"), state.api_key.encode("utf-8")
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="X-API-Key mancante o non valida.",
            )

    async def ai_guard(request: Request, state: APIState = Depends(get_state)) -> None:
        """Per-IP hourly limit + global daily cap for /api/ai/* (runs after authentication)."""
        decision = state.ai_limiter.check(_client_ip(request))
        if not decision.allowed:
            logger.warning(
                "AI rate limit hit on %s from %s: %s",
                request.url.path,
                _client_ip(request),
                decision.reason,
            )
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=decision.reason,
                headers={"Retry-After": str(decision.retry_after)},
            )

    @app.get("/health", response_model=HealthResponse, tags=["System"])
    async def health(state: APIState = Depends(get_state)) -> HealthResponse:
        db_ok = await state.storage.health_check()
        latest_ble_ts = await state.storage.get_latest_sync_timestamp(source="ble")
        effective_mode: Literal["sync", "mock", "ble"] = (
            "sync" if latest_ble_ts is not None else state.transport_mode
        )
        return HealthResponse(
            status="ok",
            mode=effective_mode,
            version=__version__,
            latest_sync_at=latest_ble_ts,
            db_ok=db_ok,
        )

    @app.get(
        "/api/logs/errors",
        response_model=list[ErrorLogEntry],
        dependencies=[Depends(require_api_key)],
        tags=["System"],
    )
    async def get_error_log(
        limit: int = Query(default=100, ge=1, le=500),
    ) -> list[ErrorLogEntry]:
        """Return the last N WARNING/ERROR lines, newest first, across the rotations."""
        # Scan a wider window so malformed lines do not shrink the caller's page.
        result: list[ErrorLogEntry] = []
        for line in reversed(_tail_log_lines(limit * (_LOG_BACKUPS + 1))):
            try:
                result.append(ErrorLogEntry.model_validate_json(line))
            except Exception:
                continue  # skip malformed lines
            if len(result) >= limit:
                break
        return result

    async def _ensure_transport(state: APIState) -> None:
        if not state.transport.is_connected:
            if state.transport_mode == "mock":
                await state.transport.connect()
            else:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Nessun dato reale sincronizzato e adattatore BLE non connesso.",
                )

    async def _serve_obd_report(
        *,
        state: APIState,
        source: Literal["auto", "mock"],
        summary_key: str,
        session_attr: str,
        collector: Callable[[ELM327Transport], Awaitable[_T]],
    ) -> _T:
        if source == "auto":
            latest_ble = await state.storage.get_latest_session(
                source="ble", required_report_key=summary_key
            )
            if latest_ble is not None:
                cached = getattr(latest_ble, session_attr, None)
                if cached is not None:
                    return cached

        if source == "mock" and state.transport_mode != "mock":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Modalità mock disabilitata in produzione.",
            )

        await _ensure_transport(state)
        try:
            return await collector(state.transport)
        except TransportError as exc:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    @app.get(
        "/api/obd/status",
        response_model=OBDStatusResponse,
        dependencies=[Depends(require_api_key)],
        tags=["OBD"],
    )
    async def obd_status(state: APIState = Depends(get_state)) -> OBDStatusResponse:
        latest_ble_ts = await state.storage.get_latest_sync_timestamp(source="ble")
        if state.transport_mode == "mock" and not state.transport.is_connected:
            await _ensure_transport(state)
        adapter = await state.transport.get_status()
        return OBDStatusResponse(
            data_source="sync" if latest_ble_ts is not None else state.transport_mode,
            last_sync_at=latest_ble_ts,
            adapter=adapter,
        )

    @app.get(
        "/api/obd/telemetry",
        response_model=TelemetrySnapshot,
        dependencies=[Depends(require_api_key)],
        tags=["OBD"],
    )
    async def obd_telemetry(
        source: Literal["auto", "mock"] = Query(default="auto"),
        state: APIState = Depends(get_state),
    ) -> TelemetrySnapshot:
        return await _serve_obd_report(
            state=state,
            source=source,
            summary_key="telemetry_snapshot",
            session_attr="telemetry_snapshot",
            collector=collect_live_telemetry,
        )

    @app.get(
        "/api/obd/dtcs",
        response_model=MultiECUDiagnosticReport,
        dependencies=[Depends(require_api_key)],
        tags=["OBD"],
    )
    async def obd_dtcs(
        source: Literal["auto", "mock"] = Query(default="auto"),
        state: APIState = Depends(get_state),
    ) -> MultiECUDiagnosticReport:
        return await _serve_obd_report(
            state=state,
            source=source,
            summary_key="multi_ecu_report",
            session_attr="multi_ecu_report",
            collector=collect_multi_ecu_dtcs,
        )

    @app.get(
        "/api/obd/readiness",
        response_model=ReadinessReport,
        dependencies=[Depends(require_api_key)],
        tags=["OBD"],
    )
    async def obd_readiness(
        source: Literal["auto", "mock"] = Query(default="auto"),
        state: APIState = Depends(get_state),
    ) -> ReadinessReport:
        return await _serve_obd_report(
            state=state,
            source=source,
            summary_key="readiness_report",
            session_attr="readiness_report",
            collector=collect_readiness,
        )

    @app.get(
        "/api/obd/hvac",
        response_model=HVACDiagnosticsReport,
        dependencies=[Depends(require_api_key)],
        tags=["OBD"],
    )
    async def obd_hvac(
        source: Literal["auto", "mock"] = Query(default="auto"),
        state: APIState = Depends(get_state),
    ) -> HVACDiagnosticsReport:
        return await _serve_obd_report(
            state=state,
            source=source,
            summary_key="hvac_report",
            session_attr="hvac_report",
            collector=collect_hvac_diagnostics,
        )

    @app.get(
        "/api/obd/freeze-frame",
        response_model=FreezeFrameReport,
        dependencies=[Depends(require_api_key)],
        tags=["OBD"],
    )
    async def obd_freeze_frame(
        source: Literal["auto", "mock"] = Query(default="auto"),
        state: APIState = Depends(get_state),
    ) -> FreezeFrameReport:
        return await _serve_obd_report(
            state=state,
            source=source,
            summary_key="freeze_frame_report",
            session_attr="freeze_frame_report",
            collector=collect_freeze_frame,
        )

    @app.get(
        "/api/obd/ecu-info",
        response_model=ECUInfo,
        dependencies=[Depends(require_api_key)],
        tags=["OBD"],
    )
    async def obd_ecu_info(
        source: Literal["auto", "mock"] = Query(default="auto"),
        state: APIState = Depends(get_state),
    ) -> ECUInfo:
        return await _serve_obd_report(
            state=state,
            source=source,
            summary_key="ecu_info",
            session_attr="ecu_info",
            collector=collect_ecu_info,
        )

    @app.post(
        "/api/sessions/sync",
        response_model=SessionDetailRecord,
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(require_api_key)],
        tags=["Sessions"],
    )
    async def sync_session(
        payload: SessionSyncPayload,
        state: APIState = Depends(get_state),
    ) -> SessionDetailRecord:
        if payload.timestamp is None:
            payload = payload.model_copy(update={"timestamp": utc_now_iso()})
        return await state.storage.save_synced_session(payload)

    @app.get(
        "/api/sessions",
        response_model=list[SessionSummaryRecord],
        dependencies=[Depends(require_api_key)],
        tags=["Sessions"],
    )
    async def list_sessions(
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        state: APIState = Depends(get_state),
    ) -> list[SessionSummaryRecord]:
        return await state.storage.list_sessions(limit=limit, offset=offset)

    @app.get(
        "/api/sessions/{session_id}",
        response_model=SessionDetailRecord,
        dependencies=[Depends(require_api_key)],
        tags=["Sessions"],
    )
    async def get_session(
        session_id: int,
        state: APIState = Depends(get_state),
    ) -> SessionDetailRecord:
        session = await state.storage.get_session(session_id)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Sessione {session_id} non trovata.",
            )
        return session

    @app.post(
        "/api/maintenance/log-entry",
        response_model=MaintenanceLogResponse,
        dependencies=[Depends(require_api_key)],
        tags=["Maintenance"],
    )
    async def create_maintenance_log_entry(
        req: MaintenanceLogRequest,
        state: APIState = Depends(get_state),
    ) -> MaintenanceLogResponse:
        session: SessionDetailRecord | None = None
        if req.session_id is not None:
            session = await state.storage.get_session(req.session_id)
            if session is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Sessione {req.session_id} non trovata.",
                )
        else:
            session = await state.storage.get_latest_session(source=None)

        row = _format_maintenance_markdown(
            odometer_km=req.odometer_km,
            session=session,
            note=req.note,
        )
        return MaintenanceLogResponse(
            odometer_km=req.odometer_km,
            session_id=session.id if session else None,
            markdown_row=row,
        )

    async def _record_ai_failure(
        state: APIState,
        *,
        prompt: str,
        error: str,
        kind: str,
        session_id: int | None,
        client_session_uuid: str | None = None,
    ) -> None:
        """Persist a failed AI attempt so it is visible in ai_analyses; never raises."""
        try:
            await state.storage.save_ai_analysis(
                prompt=prompt,
                response="",
                model=state.analyst.model,
                session_id=session_id,
                kind=kind,
                status="error",
                error=error,
                client_session_uuid=client_session_uuid,
            )
        except Exception:
            logger.exception("Could not persist failed AI attempt")

    @app.post(
        "/api/ai/analyze",
        response_model=AIAnalyzeResponse,
        dependencies=[Depends(require_api_key), Depends(ai_guard)],
        tags=["AI"],
    )
    async def ai_analyze(
        req: AIAnalyzeRequest,
        state: APIState = Depends(get_state),
    ) -> AIAnalyzeResponse:
        session: SessionDetailRecord | None = None
        if req.session_id is not None:
            session = await state.storage.get_session(req.session_id)
            if session is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Sessione {req.session_id} non trovata.",
                )
        elif req.include_latest_snapshot and (req.telemetry is None or req.dtcs is None):
            session = await state.storage.get_latest_session(source="ble")
            if session is None:
                session = await state.storage.get_latest_session(source=None)

        compare_session: SessionDetailRecord | None = None
        if req.compare_session_id is not None:
            compare_session = await state.storage.get_session(req.compare_session_id)
            if compare_session is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Sessione di confronto {req.compare_session_id} non trovata.",
                )

        telemetry = req.telemetry
        dtcs = req.dtcs
        if (
            req.include_latest_snapshot
            and telemetry is None
            and dtcs is None
            and session is None
            and state.transport_mode == "mock"
        ):
            await _ensure_transport(state)
            telemetry = await collect_live_telemetry(state.transport)
            dtcs = await collect_multi_ecu_dtcs(state.transport)

        try:
            answer, used_model = await state.analyst.analyze(
                prompt=req.prompt,
                telemetry=telemetry,
                dtcs=dtcs,
                readiness=req.readiness,
                freeze_frame=req.freeze_frame,
                hvac=req.hvac,
                session=session,
                compare_session=compare_session,
            )
        except AIConfigurationError as exc:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
        except AIUpstreamError as exc:
            logger.warning("AI analyze failed (502): %s", str(exc)[:500])
            await _record_ai_failure(
                state,
                prompt=req.prompt,
                error=str(exc),
                kind="analyze",
                session_id=session.id if session else None,
            )
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

        return await state.storage.save_ai_analysis(
            prompt=req.prompt,
            response=answer,
            model=used_model,
            session_id=session.id if session else None,
            kind="analyze",
        )

    @app.post(
        "/api/ai/explain-term",
        response_model=AIAnalyzeResponse,
        dependencies=[Depends(require_api_key), Depends(ai_guard)],
        tags=["AI"],
    )
    async def ai_explain_term(
        req: AIExplainTermRequest,
        state: APIState = Depends(get_state),
    ) -> AIAnalyzeResponse:
        try:
            answer, used_model, prompt = await state.analyst.explain_term(
                term=req.term,
                context=req.context,
                telemetry=req.telemetry,
                dtcs=req.dtcs,
                readiness=req.readiness,
                freeze_frame=req.freeze_frame,
                hvac=req.hvac,
            )
        except AIConfigurationError as exc:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
        except AIUpstreamError as exc:
            logger.warning("AI explain-term failed (502): %s", str(exc)[:500])
            await _record_ai_failure(
                state,
                prompt=req.term,
                error=str(exc),
                kind="explain_term",
                session_id=None,
            )
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

        return await state.storage.save_ai_analysis(
            prompt=prompt,
            response=answer,
            model=used_model,
            session_id=None,
            kind="explain_term",
        )

    @app.post(
        "/api/ai/session-review",
        response_model=SessionReviewResponse,
        dependencies=[Depends(require_api_key), Depends(ai_guard)],
        tags=["AI"],
    )
    async def ai_session_review(
        req: SessionReviewRequest,
        state: APIState = Depends(get_state),
    ) -> SessionReviewResponse:
        if req.session_id is not None and await state.storage.get_session(req.session_id) is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Sessione {req.session_id} non trovata.",
            )

        try:
            review, used_model, prompt = await state.analyst.review_session(
                summary=req.summary, language=req.language
            )
        except AIConfigurationError as exc:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
        except AIUpstreamError as exc:
            logger.warning("AI session-review failed (502): %s", str(exc)[:500])
            await _record_ai_failure(
                state,
                prompt=json.dumps(req.summary, ensure_ascii=False),
                error=str(exc),
                kind="session_review",
                session_id=req.session_id,
                client_session_uuid=req.client_session_uuid,
            )
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

        saved = await state.storage.save_ai_analysis(
            prompt=prompt,
            response=json.dumps(review, ensure_ascii=False),
            model=used_model,
            session_id=req.session_id,
            kind="session_review",
            client_session_uuid=req.client_session_uuid,
        )
        return SessionReviewResponse(model=used_model, analysis_id=saved.analysis_id, **review)

    @app.get(
        "/api/trends",
        response_model=TrendResponse,
        dependencies=[Depends(require_api_key)],
        tags=["Trends"],
    )
    async def get_trends(
        metric: Literal["ltft", "stft", "voltage", "coolant"] = Query(...),
        days: int = Query(default=30, ge=1, le=365),
        source: str | None = Query(default=None, max_length=32),
        state: APIState = Depends(get_state),
    ) -> TrendResponse:
        """Per-session average of a metric over the last N days, oldest first."""
        return TrendResponse.model_validate(await state.storage.get_trend(metric, days, source=source))

    @app.get(
        "/api/dtc-history",
        response_model=list[DTCHistoryItem],
        dependencies=[Depends(require_api_key)],
        tags=["Trends"],
    )
    async def get_dtc_history(
        limit: int = Query(default=200, ge=1, le=1000),
        state: APIState = Depends(get_state),
    ) -> list[DTCHistoryItem]:
        """Per DTC code: first_seen, last_seen and number of distinct sessions."""
        return [DTCHistoryItem.model_validate(r) for r in await state.storage.get_dtc_history(limit)]

    return app


app = create_app()


def main() -> None:
    """CLI entrypoint for yaris-obd-api HTTP server."""
    load_dotenv()
    host = os.getenv("YARIS_HOST", "0.0.0.0")
    port = int(os.getenv("YARIS_PORT", "8095"))
    config = uvicorn.Config("yaris_obd_mcp.api_server:app", host=host, port=port, log_level="info")
    # uvicorn.Config() runs logging.config.dictConfig, which strips every handler
    # from "uvicorn.error" after this module already attached one at import time.
    # Re-attach here so uvicorn's own ERROR records also reach error.log.
    _setup_file_logging()
    uvicorn.Server(config).run()


if __name__ == "__main__":
    main()
