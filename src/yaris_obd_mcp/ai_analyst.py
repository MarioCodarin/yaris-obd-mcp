"""OpenRouter AI technical analyst specialized for Toyota Yaris XP130 (1KR-FE)."""

from __future__ import annotations

import logging
import os
from typing import Any

import httpx

from yaris_obd_mcp.models import (
    MultiECUDiagnosticReport,
    SessionDetailRecord,
    TelemetrySnapshot,
)

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_OPENROUTER_MODEL = "anthropic/claude-haiku-5.5"

YARIS_SYSTEM_PROMPT = """Sei un consulente tecnico esperto specializzato sulla Toyota Yaris XP130 (KSP130) anno 2012, motore 1.0 3 cilindri 1KR-FE 69 CV Euro 5B, benzina, cambio manuale 5 marce (targa EN921CB, ECU motore Bosch 89661-0DF10, protocollo CAN 11-bit 500k ATSP6, ECU mappate: Motore 7E0/7E8, ABS/VSC 7B0/7B8, Clima/HVAC 7C4/7CC).

Riferimenti reali del veicolo sano:
- Temperatura liquido refrigerante a caldo: 85–95 °C (avviso sopra 98–102 °C; sotto 70 °C indica fase di riscaldamento o possibile termostato bloccato aperto se non sale).
- Tensione impianto elettrico (OBD / alternatore): 13,8–14,4 V a motore acceso; 12,3–12,6 V a quadro ON / motore spento (sotto 12,2 V indica batteria scarica o alternatore da verificare).
- Correzioni carburante STFT e LTFT Bank 1: sane entro ±10% (idealmente vicine a 0%).
- Sensore MAP al minimo a caldo (il 1KR-FE usa MAP, NON MAF): 24–35 kPa; minimo a caldo ~650–850 rpm.
- Impianto A/C: gas refrigerante HFC 134a (carica nominale 360 ± 30 g, olio compressore ND-OIL 8). Il DTC noto B1423 su centralina Clima 7C4->7CC indica pressione refrigerante anomala (<0.176 MPa o >3.03 MPa, spesso dovuta a carica R134a bassa) oppure circuito aperto/corto sul sensore pressione A/C.

Regole di risposta tassative:
1. Rispondi in italiano chiaro, pratico e strutturato per il proprietario dell'auto.
2. Non inventare mai valori, PID o codici guasto assenti dal contesto fornito: se un dato manca, dichiaralo esplicitamente.
3. Distingui sempre in modo esplicito tra:
   - controlli o manutenzioni **fai-da-te sicure** (es. ispezione visiva connettori, livello liquido a freddo, verifica batteria a riposo, filtro aria/abitacolo);
   - interventi riservati a **officina / sicurezza** (freni/ABS, airbag SRS, impianto A/C in pressione R134a che richiede recupero/ricarica con stazione omologata, lavori sotto scocca non supportati).
4. Quando ci sono DTC attivi, indica cosa riferire con precisione al meccanico."""


class AIConfigurationError(RuntimeError):
    """Raised when OPENROUTER_API_KEY is missing or unconfigured."""


class AIUpstreamError(RuntimeError):
    """Raised when OpenRouter returns a network or HTTP error."""


logger = logging.getLogger(__name__)


def _format_single_session_block(
    *,
    label: str,
    telemetry: TelemetrySnapshot | None = None,
    dtcs: MultiECUDiagnosticReport | None = None,
    session: SessionDetailRecord | None = None,
) -> list[str]:
    """Serialize one session or live snapshot into diagnostic lines."""
    sections: list[str] = []

    effective_telemetry = telemetry or (session.telemetry_snapshot if session else None)
    effective_dtcs = dtcs or (session.multi_ecu_report if session else None)

    if session is not None:
        km = f"{session.odometer_km} km" if session.odometer_km is not None else "N/D"
        sections.append(
            f"[{label} — Sessione #{session.id} | {session.timestamp} | sorgente={session.source} | km={km}]"
        )
        if session.notes:
            sections.append(f"Note sessione: {session.notes}")
    elif label:
        sections.append(f"[{label}]")

    if effective_telemetry is not None and effective_telemetry.readings:
        lines = ["[Telemetria ECM 7E8]"]
        for r in effective_telemetry.readings:
            if r.value is None:
                lines.append(f"- {r.pid} {r.name}: {r.status} ({r.note or 'nessun dato'})")
                continue
            extra = f" ({r.secondary_value} {r.secondary_unit})" if r.secondary_value is not None else ""
            note = f" | nota: {r.note}" if r.note else ""
            lines.append(f"- {r.pid} {r.name}: {r.value} {r.unit}{extra} [{r.status}]{note}")
        if effective_telemetry.summary_notes:
            lines.append("Riepilogo: " + "; ".join(effective_telemetry.summary_notes))
        sections.append("\n".join(lines))
    elif session is not None and session.samples:
        last = session.samples[-1]
        sections.append(
            "[Ultimo sample registrato]\n"
            f"- timestamp={last.timestamp}, rpm={last.rpm}, coolant_c={last.coolant_temp_c}, "
            f"stft={last.stft}%, ltft={last.ltft}%, map_kpa={last.map_kpa}, "
            f"voltage_v={last.voltage_v}V, throttle={last.throttle_pct}%"
        )

    if effective_dtcs is not None:
        dtc_lines = [f"[Scansione DTC Multi-ECU (totale={effective_dtcs.total_dtcs})]"]
        for ecu in effective_dtcs.ecu_results:
            if not ecu.dtcs:
                dtc_lines.append(f"- {ecu.ecu_name} ({ecu.tx_header}->{ecu.rx_header}): nessun DTC")
            else:
                for d in ecu.dtcs:
                    dtc_lines.append(
                        f"- {ecu.ecu_name} ({ecu.tx_header}->{ecu.rx_header}): {d.code} [{d.state}] - {d.description}"
                    )
        sections.append("\n".join(dtc_lines))
    elif session is not None and session.dtcs:
        dtc_lines = ["[DTC salvati nella sessione]"]
        for d in session.dtcs:
            dtc_lines.append(f"- {d.ecu}: {d.code} [{d.status}] - {d.description}")
        sections.append("\n".join(dtc_lines))

    if session is not None and session.readiness_report is not None:
        r = session.readiness_report
        sections.append(
            f"[Readiness] MIL={'ON' if r.mil_on else 'OFF'}, DTC emissioni={r.emissions_dtc_count}, "
            f"distanza da clear={r.distance_since_clear_km} km, warm-ups={r.warmups_since_clear}"
        )

    if session is not None and session.hvac_report is not None:
        h = session.hvac_report
        hvac_notes = "; ".join(h.troubleshooting_notes) if h.troubleshooting_notes else "nessuna nota"
        sections.append(
            f"[Clima/HVAC {h.tx_header}->{h.rx_header}] DTC={len(h.dtcs)}, note: {hvac_notes}"
        )

    if session is not None and session.freeze_frame_report is not None:
        ff = session.freeze_frame_report
        sections.append(
            f"[Freeze Frame ECM] DTC trigger={ff.dtc_code or 'nessuno'}, letture={len(ff.readings)}"
        )

    return sections


def format_diagnostic_context(
    *,
    telemetry: TelemetrySnapshot | None = None,
    dtcs: MultiECUDiagnosticReport | None = None,
    session: SessionDetailRecord | None = None,
    compare_session: SessionDetailRecord | None = None,
) -> str:
    """Serialize available telemetry, DTCs, and optional comparison session into context."""
    sections = _format_single_session_block(
        label="Sessione Principale / Attuale" if compare_session is not None else "",
        telemetry=telemetry,
        dtcs=dtcs,
        session=session,
    )
    if compare_session is not None:
        sections.extend(
            _format_single_session_block(
                label="Sessione di Confronto (Storica)",
                session=compare_session,
            )
        )
    return "\n\n".join(sections) if sections else "Nessun dato telemetrico o DTC allegato alla richiesta."


class OpenRouterAnalyst:
    """Async OpenRouter chat completions client for Yaris diagnostics."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        referer: str = "http://37.27.13.233",
        app_title: str = "YarisOBD",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._referer = referer
        self._app_title = app_title
        self._transport = transport

    @property
    def model(self) -> str:
        if self._model:
            return self._model
        return os.getenv("OPENROUTER_MODEL", DEFAULT_OPENROUTER_MODEL).strip() or DEFAULT_OPENROUTER_MODEL

    def _resolve_api_key(self) -> str:
        key = (self._api_key if self._api_key is not None else os.getenv("OPENROUTER_API_KEY", "")).strip()
        if not key or key.startswith("REPLACE_WITH"):
            raise AIConfigurationError(
                "OPENROUTER_API_KEY non configurata sul server. Inseriscila in /opt/yaris-obd-mcp/.env e riavvia yaris-obd-api."
            )
        return key

    async def analyze(
        self,
        *,
        prompt: str,
        telemetry: TelemetrySnapshot | None = None,
        dtcs: MultiECUDiagnosticReport | None = None,
        session: SessionDetailRecord | None = None,
        compare_session: SessionDetailRecord | None = None,
    ) -> tuple[str, str]:
        """Call OpenRouter and return (response_text, used_model)."""
        api_key = self._resolve_api_key()
        used_model = self.model
        context_block = format_diagnostic_context(
            telemetry=telemetry,
            dtcs=dtcs,
            session=session,
            compare_session=compare_session,
        )

        user_content = (
            f"Domanda utente:\n{prompt.strip()}\n\n"
            f"Contesto diagnostico reale disponibile:\n{context_block}"
        )

        payload: dict[str, Any] = {
            "model": used_model,
            "temperature": 0.2,
            "max_tokens": 900,
            "messages": [
                {"role": "system", "content": YARIS_SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "HTTP-Referer": self._referer,
            "X-Title": self._app_title,
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(timeout=45.0, transport=self._transport) as client:
            try:
                resp = await client.post(OPENROUTER_URL, json=payload, headers=headers)
            except httpx.HTTPError as exc:
                logger.error("OpenRouter network error: %s", exc)
                raise AIUpstreamError(f"Errore di rete verso OpenRouter: {exc}") from exc

        if resp.status_code >= 400:
            logger.error("OpenRouter HTTP %s: %s", resp.status_code, resp.text[:300])
            raise AIUpstreamError(
                f"OpenRouter ha risposto HTTP {resp.status_code}: {resp.text[:300]}"
            )

        try:
            data = resp.json()
            if not isinstance(data, dict):
                raise TypeError("Payload JSON non è un oggetto")
            choices = data.get("choices")
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                raise KeyError("Campo choices mancante o non valido")
            message = choices[0].get("message")
            if not isinstance(message, dict) or not message.get("content"):
                raise KeyError("Contenuto testuale assente")
            content = str(message["content"]).strip()
            if not content:
                raise ValueError("Contenuto vuoto")
            resolved_model = str(data.get("model") or used_model)
        except (ValueError, TypeError, AttributeError, KeyError) as exc:
            raise AIUpstreamError(f"Risposta OpenRouter non valida: {exc}") from exc

        return content, resolved_model
