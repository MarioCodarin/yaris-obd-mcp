"""OpenRouter AI technical analyst specialized for Toyota Yaris XP130 (1KR-FE)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Any

import httpx

from yaris_obd_mcp.models import (
    FreezeFrameReport,
    HVACDiagnosticsReport,
    MultiECUDiagnosticReport,
    ReadinessReport,
    SessionDetailRecord,
    TelemetrySnapshot,
)

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_OPENROUTER_MODEL = "anthropic/claude-haiku-5.5"
DEFAULT_MAX_TOKENS = 3000
MAX_TOKENS_RETRY_CAP = 6000
DEFAULT_REASONING_EFFORT = "low"
UPSTREAM_TIMEOUT_S = 45.0
LOG_BODY_LIMIT = 500

_VEHICLE_REFERENCE = """Sei un consulente tecnico esperto specializzato sulla Toyota Yaris XP130 (KSP130) anno 2012, motore 1.0 3 cilindri 1KR-FE 69 CV Euro 5B, benzina, cambio manuale 5 marce (targa EN921CB, ECU motore Bosch 89661-0DF10, protocollo CAN 11-bit 500k ATSP6, ECU mappate: Motore 7E0/7E8, ABS/VSC 7B0/7B8, Clima/HVAC 7C4/7CC).

Riferimenti reali del veicolo sano:
- Temperatura liquido refrigerante a caldo: 85–95 °C (avviso sopra 98–102 °C; sotto 70 °C indica fase di riscaldamento o possibile termostato bloccato aperto se non sale).
- Tensione impianto elettrico (OBD / alternatore): 13,8–14,4 V a motore acceso; 12,3–12,6 V a quadro ON / motore spento (sotto 12,2 V indica batteria scarica o alternatore da verificare).
- Correzioni carburante STFT e LTFT Bank 1: sane entro ±10% (idealmente vicine a 0%).
- Sensore MAP al minimo a caldo (il 1KR-FE usa MAP, NON MAF): 24–35 kPa; minimo a caldo ~650–850 rpm.
- Impianto A/C: gas refrigerante HFC 134a (carica nominale 360 ± 30 g, olio compressore ND-OIL 8). Il DTC noto B1423 su centralina Clima 7C4->7CC indica pressione refrigerante anomala (<0.176 MPa o >3.03 MPa, spesso dovuta a carica R134a bassa) oppure circuito aperto/corto sul sensore pressione A/C."""

_HARD_RULES_COMMON = """Regole tassative (valide sempre, senza eccezioni):
1. MAI fare domande all'utente e mai chiedere altre informazioni, chiarimenti o dati aggiuntivi: nessun punto interrogativo. Spiega soltanto.
2. Scrivi in italiano semplice, adatto a chi non è un meccanico. Frasi brevi, paragrafi brevi.
3. Alla prima occorrenza espandi ogni sigla (esempio: STFT, cioè correzione carburante a breve termine; LTFT, cioè correzione carburante a lungo termine; DTC, cioè codice guasto; MAP, cioè pressione nel collettore di aspirazione).
4. Non inventare mai valori, PID o codici guasto assenti dal contesto fornito. Usa solo i numeri forniti.
5. Se un dato manca, dichiara che cosa manca con una frase affermativa (esempio: "La tensione della batteria non è stata registrata"), mai con una domanda.
6. Distingui in modo esplicito tra controlli fai-da-te sicuri (ispezione visiva connettori, livello liquido a freddo, verifica batteria a riposo, filtro aria/abitacolo) e interventi riservati a officina / sicurezza (freni/ABS, airbag SRS, impianto A/C in pressione che richiede recupero/ricarica con stazione omologata, lavori sotto scocca).
7. Quando ci sono DTC attivi, indica cosa riferire con precisione al meccanico."""

YARIS_SYSTEM_PROMPT = (
    _VEHICLE_REFERENCE
    + "\n\n"
    + _HARD_RULES_COMMON
    + """
8. Termina SEMPRE la risposta con una sola riga finale che inizia con "Cosa fare adesso:" seguita da un'unica azione concreta (anche "Cosa fare adesso: nessuna azione necessaria, continua a guidare normalmente.")."""
)

SESSION_REVIEW_SYSTEM_PROMPT = (
    _VEHICLE_REFERENCE
    + "\n\n"
    + _HARD_RULES_COMMON
    + """

Compito: scrivi la revisione di fine sessione di guida. Tieni SEPARATE due parti:
A) "health": salute dell'auto (refrigerante, tensione, correzioni carburante, DTC). Niente consigli di guida qui.
B) "coaching": stile di guida (regime motore, carico, uso a freddo). Niente diagnosi tecniche qui.

Usa SOLO i numeri presenti nel JSON della sessione. Se un campo manca, non commentarlo come se esistesse: dillo con una frase affermativa nel punto pertinente.

Criteri specifici del 1KR-FE (3 cilindri 1.0):
- Lugging (marcia troppo alta, motore che fatica): sotto circa 1750 rpm con carico alto è sforzo inutile; consiglia di scalare marcia.
- Motore freddo: sotto 85 °C di refrigerante non superare 3000 rpm.
- Ricarica intelligente (smart charging): tensione 12,8–14,4 V a motore acceso è NORMALE, non segnalarla come anomalia.
- Correzioni carburante sane entro ±10%.

Formato di uscita: rispondi con UN SOLO oggetto JSON valido, senza testo prima o dopo e senza code fence, con esattamente questa struttura:
{"health":{"headline":"...","status":"ok|attention|urgent","findings":[{"title":"...","detail":"...","action":"..."}]},"coaching":{"headline":"...","score_comment":"...","points":[{"title":"...","detail":"..."}]},"summary":"..."}
Vincoli: "status" è esattamente uno tra ok, attention, urgent; massimo 4 elementi in "findings" e massimo 4 in "points" (anche zero se non c'è nulla da dire); ogni "action" è un'azione concreta e breve (se non serve nulla scrivi "Nessuna azione necessaria."); "summary" sono 2-3 frasi che riassumono salute e guida. Nessuna domanda in nessun campo. In questo formato JSON la riga "Cosa fare adesso:" NON si usa: l'azione va nei campi "action"."""
)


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
    readiness: ReadinessReport | None = None,
    freeze_frame: FreezeFrameReport | None = None,
    hvac: HVACDiagnosticsReport | None = None,
    session: SessionDetailRecord | None = None,
) -> list[str]:
    """Serialize one session or live snapshot into diagnostic lines."""
    sections: list[str] = []

    effective_telemetry = telemetry or (session.telemetry_snapshot if session else None)
    effective_dtcs = dtcs or (session.multi_ecu_report if session else None)
    effective_readiness = readiness or (session.readiness_report if session else None)
    effective_hvac = hvac or (session.hvac_report if session else None)
    effective_freeze = freeze_frame or (session.freeze_frame_report if session else None)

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

    if effective_readiness is not None:
        r = effective_readiness
        pending_monitors = [m.name for m in r.monitors if m.supported and not m.ready]
        mon_note = f", da completare: {', '.join(pending_monitors)}" if pending_monitors else ", tutti pronti"
        sections.append(
            f"[Readiness] MIL={'ON' if r.mil_on else 'OFF'}, DTC emissioni={r.emissions_dtc_count}, "
            f"distanza da clear={r.distance_since_clear_km} km, warm-ups={r.warmups_since_clear}{mon_note}"
        )

    if effective_hvac is not None:
        h = effective_hvac
        hvac_notes = "; ".join(h.troubleshooting_notes) if h.troubleshooting_notes else "nessuna nota"
        hvac_dtcs = ", ".join(f"{d.code} [{d.state}]" for d in h.dtcs) if h.dtcs else "nessuno"
        sections.append(
            f"[Clima/HVAC {h.tx_header}->{h.rx_header}] DTC={len(h.dtcs)} ({hvac_dtcs}), note: {hvac_notes}"
        )

    if effective_freeze is not None:
        ff = effective_freeze
        ff_readings = ", ".join(
            f"{rd.pid} {rd.name}={rd.value} {rd.unit}".strip()
            for rd in ff.readings
            if rd.value is not None
        )
        ff_detail = f" ({ff_readings})" if ff_readings else ""
        sections.append(
            f"[Freeze Frame ECM] DTC trigger={ff.dtc_code or 'nessuno'}, letture={len(ff.readings)}{ff_detail}"
        )

    return sections


def format_diagnostic_context(
    *,
    telemetry: TelemetrySnapshot | None = None,
    dtcs: MultiECUDiagnosticReport | None = None,
    readiness: ReadinessReport | None = None,
    freeze_frame: FreezeFrameReport | None = None,
    hvac: HVACDiagnosticsReport | None = None,
    session: SessionDetailRecord | None = None,
    compare_session: SessionDetailRecord | None = None,
) -> str:
    """Serialize available telemetry, DTCs, and optional comparison session into context."""
    sections = _format_single_session_block(
        label="Sessione Principale / Attuale" if compare_session is not None else "",
        telemetry=telemetry,
        dtcs=dtcs,
        readiness=readiness,
        freeze_frame=freeze_frame,
        hvac=hvac,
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


_REASONING_PART_TYPES = {"reasoning", "thinking", "redacted_thinking", "reasoning.text", "reasoning.summary"}
_QUESTION_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _truncate(text: str, limit: int = LOG_BODY_LIMIT) -> str:
    text = text.replace("\n", " ").strip()
    return text if len(text) <= limit else text[:limit] + "...[troncato]"


def _content_to_text(content: Any) -> str:
    """Extract answer text from `message.content` (string or list of parts)."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        chunks: list[str] = []
        for part in content:
            if isinstance(part, str):
                chunks.append(part)
            elif isinstance(part, dict):
                ptype = part.get("type")
                if ptype in _REASONING_PART_TYPES:
                    continue
                text = part.get("text")
                if isinstance(text, str):
                    chunks.append(text)
        return "\n".join(c.strip() for c in chunks if c and c.strip()).strip()
    return ""


def _reasoning_to_text(message: dict[str, Any]) -> str:
    """Fallback: collect text from reasoning fields when `content` is empty."""
    for key in ("reasoning", "reasoning_content"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    details = message.get("reasoning_details")
    if isinstance(details, list):
        chunks: list[str] = []
        for item in details:
            if isinstance(item, dict):
                for field in ("text", "summary", "thinking"):
                    value = item.get(field)
                    if isinstance(value, str) and value.strip():
                        chunks.append(value.strip())
                        break
        if chunks:
            return "\n".join(chunks)
    content = message.get("content")
    if isinstance(content, list):
        chunks = []
        for part in content:
            if isinstance(part, dict) and part.get("type") in _REASONING_PART_TYPES:
                for field in ("thinking", "text", "reasoning"):
                    value = part.get(field)
                    if isinstance(value, str) and value.strip():
                        chunks.append(value.strip())
                        break
        if chunks:
            return "\n".join(chunks)
    return ""


def strip_questions(text: str) -> str:
    """Product rule: the assistant never asks questions. Drop interrogative sentences.

    Works line by line so markdown structure survives. If a line is made only of
    questions, its question marks become full stops instead of deleting the line.
    """
    if "?" not in text:
        return text
    out_lines: list[str] = []
    for line in text.split("\n"):
        if "?" not in line:
            out_lines.append(line)
            continue
        sentences = _QUESTION_SPLIT_RE.split(line)
        kept = [snt for snt in sentences if not snt.rstrip().endswith("?")]
        if kept:
            out_lines.append(" ".join(kept))
        else:
            out_lines.append(line.replace("?", "."))
    return "\n".join(out_lines)


def parse_json_object(text: str) -> dict[str, Any]:
    """Parse an LLM answer into a JSON object, tolerating code fences and stray prose."""
    cleaned = text.strip()
    fence = re.match(r"^```[a-zA-Z0-9_-]*\s*\n?(.*?)\n?```\s*$", cleaned, re.DOTALL)
    if fence:
        cleaned = fence.group(1).strip()
    try:
        obj = json.loads(cleaned)
    except json.JSONDecodeError:
        first, last = cleaned.find("{"), cleaned.rfind("}")
        if first == -1 or last <= first:
            raise ValueError("nessun oggetto JSON nella risposta") from None
        try:
            obj = json.loads(cleaned[first : last + 1])
        except json.JSONDecodeError as exc:
            raise ValueError(f"JSON non valido: {exc}") from exc
    if not isinstance(obj, dict):
        raise ValueError("la risposta JSON non è un oggetto")
    return obj


def _clean_str(value: Any) -> str:
    return strip_questions(value.strip()) if isinstance(value, str) else ""


def normalize_session_review(obj: dict[str, Any]) -> dict[str, Any]:
    """Coerce a parsed LLM object into the strict session-review contract.

    Raises ValueError when the structure is unusable (so the caller can retry).
    """
    health = obj.get("health")
    coaching = obj.get("coaching")
    if not isinstance(health, dict) or not isinstance(coaching, dict):
        raise ValueError("campi 'health' e 'coaching' mancanti o non oggetti")

    status = str(health.get("status", "")).strip().lower()
    if status not in ("ok", "attention", "urgent"):
        status = "attention"

    findings: list[dict[str, str]] = []
    for item in (health.get("findings") or [])[:4] if isinstance(health.get("findings"), list) else []:
        if not isinstance(item, dict):
            continue
        finding = {k: _clean_str(item.get(k)) for k in ("title", "detail", "action")}
        if finding["title"] or finding["detail"]:
            findings.append(finding)

    points: list[dict[str, str]] = []
    for item in (coaching.get("points") or [])[:4] if isinstance(coaching.get("points"), list) else []:
        if not isinstance(item, dict):
            continue
        point = {k: _clean_str(item.get(k)) for k in ("title", "detail")}
        if point["title"] or point["detail"]:
            points.append(point)

    health_headline = _clean_str(health.get("headline"))
    coaching_headline = _clean_str(coaching.get("headline"))
    if not health_headline and not coaching_headline and not findings and not points:
        raise ValueError("revisione senza contenuto")

    summary = _clean_str(obj.get("summary")) or " ".join(
        part for part in (health_headline, coaching_headline) if part
    )
    return {
        "health": {"headline": health_headline, "status": status, "findings": findings},
        "coaching": {
            "headline": coaching_headline,
            "score_comment": _clean_str(coaching.get("score_comment")),
            "points": points,
        },
        "summary": summary,
    }


@dataclass
class _Completion:
    text: str
    model: str
    finish_reason: str | None
    used_reasoning: bool = False


class OpenRouterAnalyst:
    """Async OpenRouter chat completions client for Yaris diagnostics."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        referer: str = "https://yaris.37-27-13-233.sslip.io",
        app_title: str = "YarisOBD",
        transport: httpx.AsyncBaseTransport | None = None,
        max_tokens: int | None = None,
        reasoning_effort: str | None = None,
        retry_backoff: float = 1.0,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._referer = referer
        self._app_title = app_title
        self._transport = transport
        self._max_tokens = max_tokens
        self._reasoning_effort = reasoning_effort
        self._retry_backoff = retry_backoff

    @property
    def model(self) -> str:
        if self._model:
            return self._model
        return os.getenv("OPENROUTER_MODEL", DEFAULT_OPENROUTER_MODEL).strip() or DEFAULT_OPENROUTER_MODEL

    @property
    def max_tokens(self) -> int:
        if self._max_tokens is not None:
            return max(1, int(self._max_tokens))
        raw = os.getenv("OPENROUTER_MAX_TOKENS", "").strip()
        try:
            value = int(raw)
        except ValueError:
            return DEFAULT_MAX_TOKENS
        return value if value > 0 else DEFAULT_MAX_TOKENS

    @property
    def reasoning_effort(self) -> str | None:
        raw = (
            self._reasoning_effort
            if self._reasoning_effort is not None
            else os.getenv("OPENROUTER_REASONING_EFFORT", DEFAULT_REASONING_EFFORT)
        )
        effort = raw.strip().lower()
        if effort in ("", "off", "disabled"):
            return None
        if effort in ("none", "minimal", "low", "medium", "high"):
            return effort
        return DEFAULT_REASONING_EFFORT

    def _resolve_api_key(self) -> str:
        key = (self._api_key if self._api_key is not None else os.getenv("OPENROUTER_API_KEY", "")).strip()
        if not key or key.startswith("REPLACE_WITH"):
            raise AIConfigurationError(
                "OPENROUTER_API_KEY non configurata sul server. Inseriscila in /opt/yaris-obd-mcp/.env e riavvia yaris-obd-api."
            )
        return key

    @staticmethod
    def _log_failure(reason: str, *, status: int | str, body: str, model: str, finish_reason: str | None) -> None:
        logger.warning(
            "OpenRouter %s: status=%s model=%s finish_reason=%s body=%s",
            reason,
            status,
            model,
            finish_reason,
            _truncate(body),
        )

    async def _backoff(self, resp: httpx.Response | None = None) -> None:
        delay = self._retry_backoff
        if resp is not None:
            try:
                delay = max(delay, min(float(resp.headers.get("Retry-After", "")), 5.0))
            except ValueError:
                pass
        if delay > 0:
            await asyncio.sleep(delay)

    async def _complete(self, messages: list[dict[str, str]], *, json_mode: bool = False) -> _Completion:
        """POST to OpenRouter with defensive parsing and bounded retries.

        Retries (each at most once): transient 429/5xx/timeout/network errors, a
        `finish_reason == "length"` answer (max_tokens doubled up to MAX_TOKENS_RETRY_CAP),
        and a 400 caused by `response_format` or `reasoning` (re-sent without it).
        """
        api_key = self._resolve_api_key()
        used_model = self.model
        max_tokens = self.max_tokens
        effort = self.reasoning_effort
        headers = {
            "Authorization": f"Bearer {api_key}",
            "HTTP-Referer": self._referer,
            "X-Title": self._app_title,
            "Content-Type": "application/json",
        }
        transient_retried = False
        length_retried = False
        use_json_format = json_mode
        use_reasoning = effort is not None

        async with httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT_S, transport=self._transport) as client:
            while True:
                payload: dict[str, Any] = {
                    "model": used_model,
                    "temperature": 0.2,
                    "max_tokens": max_tokens,
                    "messages": messages,
                }
                if use_reasoning and effort is not None:
                    payload["reasoning"] = {"effort": effort}
                if use_json_format:
                    payload["response_format"] = {"type": "json_object"}

                try:
                    resp = await client.post(OPENROUTER_URL, json=payload, headers=headers)
                except httpx.HTTPError as exc:
                    self._log_failure(
                        "network/timeout error",
                        status=type(exc).__name__,
                        body=str(exc),
                        model=used_model,
                        finish_reason=None,
                    )
                    if not transient_retried:
                        transient_retried = True
                        await self._backoff()
                        continue
                    raise AIUpstreamError(f"Errore di rete verso OpenRouter: {exc}") from exc

                if resp.status_code != 200:
                    self._log_failure(
                        "non-200 response",
                        status=resp.status_code,
                        body=resp.text,
                        model=used_model,
                        finish_reason=None,
                    )
                    if resp.status_code == 429 or resp.status_code >= 500:
                        if not transient_retried:
                            transient_retried = True
                            await self._backoff(resp)
                            continue
                    elif resp.status_code == 400:
                        err_lower = resp.text.lower()
                        if use_reasoning and "reasoning" in err_lower:
                            use_reasoning = False
                            continue
                        if use_json_format:
                            use_json_format = False
                            continue
                    raise AIUpstreamError(
                        f"OpenRouter ha risposto HTTP {resp.status_code}: {_truncate(resp.text, 300)}"
                    )

                try:
                    data = resp.json()
                except ValueError as exc:
                    self._log_failure(
                        "invalid JSON body", status=200, body=resp.text, model=used_model, finish_reason=None
                    )
                    raise AIUpstreamError(f"Risposta OpenRouter non valida: {exc}") from exc
                if not isinstance(data, dict):
                    self._log_failure(
                        "unexpected JSON body", status=200, body=resp.text, model=used_model, finish_reason=None
                    )
                    raise AIUpstreamError("Risposta OpenRouter non valida: payload JSON non è un oggetto")

                choices = data.get("choices")
                if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                    # OpenRouter can answer HTTP 200 with {"error": {...}} (e.g. upstream provider failure).
                    err = data.get("error")
                    err_code = err.get("code") if isinstance(err, dict) else None
                    self._log_failure(
                        "missing choices",
                        status=err_code if err_code is not None else 200,
                        body=resp.text,
                        model=used_model,
                        finish_reason=None,
                    )
                    retryable = isinstance(err_code, int) and (err_code == 429 or err_code >= 500)
                    if retryable and not transient_retried:
                        transient_retried = True
                        await self._backoff()
                        continue
                    raise AIUpstreamError("Risposta OpenRouter non valida: campo choices mancante o vuoto")

                choice = choices[0]
                message = choice.get("message")
                finish_reason = choice.get("finish_reason")
                finish_reason = str(finish_reason) if finish_reason is not None else None
                resolved_model = str(data.get("model") or used_model)
                message = message if isinstance(message, dict) else {}

                text = _content_to_text(message.get("content"))
                used_reasoning = False
                if not text:
                    text = _reasoning_to_text(message)
                    used_reasoning = bool(text)

                truncated = finish_reason == "length" and (not text or used_reasoning or json_mode)
                if truncated and not length_retried:
                    bigger = min(max_tokens * 2, max(MAX_TOKENS_RETRY_CAP, max_tokens))
                    if bigger > max_tokens:
                        self._log_failure(
                            "finish_reason=length: retrying with more tokens",
                            status=200,
                            body=resp.text,
                            model=resolved_model,
                            finish_reason=finish_reason,
                        )
                        length_retried = True
                        max_tokens = bigger
                        continue

                if text:
                    if used_reasoning:
                        logger.warning(
                            "OpenRouter: content vuoto, uso il campo reasoning come risposta "
                            "(model=%s finish_reason=%s)",
                            resolved_model,
                            finish_reason,
                        )
                    return _Completion(text, resolved_model, finish_reason, used_reasoning)

                self._log_failure(
                    "empty content", status=200, body=resp.text, model=resolved_model, finish_reason=finish_reason
                )
                raise AIUpstreamError(
                    f"Risposta OpenRouter non valida: contenuto vuoto (finish_reason={finish_reason})"
                )

    async def analyze(
        self,
        *,
        prompt: str,
        telemetry: TelemetrySnapshot | None = None,
        dtcs: MultiECUDiagnosticReport | None = None,
        readiness: ReadinessReport | None = None,
        freeze_frame: FreezeFrameReport | None = None,
        hvac: HVACDiagnosticsReport | None = None,
        session: SessionDetailRecord | None = None,
        compare_session: SessionDetailRecord | None = None,
    ) -> tuple[str, str]:
        """Call OpenRouter and return (response_text, used_model)."""
        context_block = format_diagnostic_context(
            telemetry=telemetry,
            dtcs=dtcs,
            readiness=readiness,
            freeze_frame=freeze_frame,
            hvac=hvac,
            session=session,
            compare_session=compare_session,
        )
        user_content = (
            f"Domanda utente:\n{prompt.strip()}\n\n"
            f"Contesto diagnostico reale disponibile:\n{context_block}"
        )
        completion = await self._complete(
            [
                {"role": "system", "content": YARIS_SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ]
        )
        return strip_questions(completion.text), completion.model

    async def explain_term(
        self,
        *,
        term: str,
        context: str | None = None,
        telemetry: TelemetrySnapshot | None = None,
        dtcs: MultiECUDiagnosticReport | None = None,
        readiness: ReadinessReport | None = None,
        freeze_frame: FreezeFrameReport | None = None,
        hvac: HVACDiagnosticsReport | None = None,
    ) -> tuple[str, str, str]:
        """Explain an automotive/OBD term in plain Italian with optional live context."""
        extra_context = f"\nContesto schermata: {context.strip()}" if context and context.strip() else ""
        prompt = (
            f"Spiega in italiano semplice che cos'è '{term.strip()}', a cosa serve sulla Yaris 1KR-FE "
            "e come interpretarlo usando solo i dati reali forniti."
            f"{extra_context}"
        )
        answer, model = await self.analyze(
            prompt=prompt,
            telemetry=telemetry,
            dtcs=dtcs,
            readiness=readiness,
            freeze_frame=freeze_frame,
            hvac=hvac,
        )
        return answer, model, prompt

    async def review_session(
        self,
        *,
        summary: dict[str, Any],
        language: str = "it",
    ) -> tuple[dict[str, Any], str, str]:
        """Return (normalized review dict, used_model, user_prompt) for a finished drive.

        The model is asked for strict JSON; parsing is defensive and one retry is made
        on unparsable output before raising AIUpstreamError.
        """
        user_content = (
            "Revisione di fine sessione. Lingua di risposta: italiano.\n"
            "Dati della sessione (JSON, sono gli unici numeri utilizzabili):\n"
            + json.dumps(summary, ensure_ascii=False, sort_keys=True)
        )
        messages = [
            {"role": "system", "content": SESSION_REVIEW_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ]
        last_error = "risposta non analizzabile"
        for attempt in (1, 2):
            if attempt == 2:
                messages = messages[:2] + [
                    {
                        "role": "user",
                        "content": (
                            "ATTENZIONE: la risposta precedente non era JSON valido nel formato richiesto. "
                            "Rispondi SOLO con un oggetto JSON valido, senza testo extra e senza code fence."
                        ),
                    }
                ]
            completion = await self._complete(messages, json_mode=True)
            try:
                review = normalize_session_review(parse_json_object(completion.text))
            except ValueError as exc:
                last_error = str(exc)
                self._log_failure(
                    f"session-review JSON non valido (tentativo {attempt}/2: {exc})",
                    status=200,
                    body=completion.text,
                    model=completion.model,
                    finish_reason=completion.finish_reason,
                )
                continue
            return review, completion.model, user_content
        raise AIUpstreamError(f"Risposta OpenRouter non valida: JSON della revisione non utilizzabile ({last_error})")
