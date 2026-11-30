"""OpenRouter robustness, session review, AI guard rails and trend endpoints."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from yaris_obd_mcp.ai_analyst import (
    SESSION_REVIEW_SYSTEM_PROMPT,
    YARIS_SYSTEM_PROMPT,
    AIUpstreamError,
    OpenRouterAnalyst,
    normalize_session_review,
    parse_json_object,
    strip_questions,
)
from yaris_obd_mcp.api_server import create_app
from yaris_obd_mcp.rate_limit import AIRateLimiter
from yaris_obd_mcp.storage import YarisStorage

ANALYST_LOGGER = "yaris_obd_mcp.ai_analyst"


def _ok(content: Any = "Risposta di prova.", finish_reason: str = "stop", **message: Any) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": "anthropic/claude-haiku-5.5",
            "choices": [
                {
                    "finish_reason": finish_reason,
                    "message": {"role": "assistant", "content": content, **message},
                }
            ],
        },
    )


class _Script:
    """MockTransport handler replaying a list of responses/exceptions and recording bodies."""

    def __init__(self, *steps: httpx.Response | Exception | Callable[[], httpx.Response]) -> None:
        self.steps = list(steps)
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(json.loads(request.content.decode("utf-8")))
        step = self.steps[min(len(self.bodies) - 1, len(self.steps) - 1)]
        if isinstance(step, Exception):
            raise step
        return step() if callable(step) else step

    def analyst(self, **kwargs: Any) -> OpenRouterAnalyst:
        kwargs.setdefault("retry_backoff", 0)
        return OpenRouterAnalyst(
            api_key="k", model="anthropic/claude-haiku-5.5", transport=httpx.MockTransport(self), **kwargs
        )


# ---------------------------------------------------------------------------
# OpenRouterAnalyst.analyze robustness
# ---------------------------------------------------------------------------


async def test_default_max_tokens_is_3000_and_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENROUTER_MAX_TOKENS", raising=False)
    monkeypatch.delenv("OPENROUTER_REASONING_EFFORT", raising=False)
    script = _Script(_ok())
    await script.analyst().analyze(prompt="ciao")
    assert script.bodies[0]["max_tokens"] == 3000
    assert script.bodies[0]["reasoning"] == {"effort": "low"}

    monkeypatch.setenv("OPENROUTER_MAX_TOKENS", "1200")
    monkeypatch.setenv("OPENROUTER_REASONING_EFFORT", "off")
    script = _Script(_ok())
    await script.analyst().analyze(prompt="ciao")
    assert script.bodies[0]["max_tokens"] == 1200
    assert "reasoning" not in script.bodies[0]


async def test_empty_content_logs_warning_and_raises(caplog: pytest.LogCaptureFixture) -> None:
    script = _Script(_ok(content="", finish_reason="stop"))
    with caplog.at_level(logging.WARNING, logger=ANALYST_LOGGER):
        with pytest.raises(AIUpstreamError, match="vuoto"):
            await script.analyst().analyze(prompt="ciao")
    assert len(script.bodies) == 1  # finish_reason=stop: no retry
    record = next(r for r in caplog.records if "empty content" in r.getMessage())
    assert record.levelno == logging.WARNING
    msg = record.getMessage()
    assert "status=200" in msg and "finish_reason=stop" in msg and "anthropic/claude-haiku-5.5" in msg


async def test_length_cutoff_with_empty_content_retries_once_with_doubled_tokens(
    caplog: pytest.LogCaptureFixture,
) -> None:
    script = _Script(_ok(content="", finish_reason="length"), _ok("Risposta completa."))
    with caplog.at_level(logging.WARNING, logger=ANALYST_LOGGER):
        text, model = await script.analyst().analyze(prompt="ciao")
    assert text == "Risposta completa."
    assert [b["max_tokens"] for b in script.bodies] == [3000, 6000]
    assert any("finish_reason=length" in r.getMessage() for r in caplog.records)


async def test_length_retry_is_capped_at_6000_and_happens_only_once() -> None:
    script = _Script(_ok(content="", finish_reason="length"))
    with pytest.raises(AIUpstreamError):
        await script.analyst(max_tokens=4000).analyze(prompt="ciao")
    assert [b["max_tokens"] for b in script.bodies] == [4000, 6000]


async def test_review_session_retries_truncated_json_with_doubled_tokens() -> None:
    script = _Script(
        _ok(content='{"health":{"headline":"Tagliato', finish_reason="length"),
        _ok(content=json.dumps(GOOD_REVIEW), finish_reason="stop"),
    )
    review, _, _ = await script.analyst().review_session(summary={"score": 82})
    assert review["health"]["status"] == "ok"
    assert [b["max_tokens"] for b in script.bodies] == [3000, 6000]


async def test_reasoning_400_is_dropped_and_retried() -> None:
    script = _Script(httpx.Response(400, text="reasoning parameter unsupported"), _ok("Ok."))
    text, _ = await script.analyst().analyze(prompt="ciao")
    assert text == "Ok."
    assert "reasoning" in script.bodies[0]
    assert "reasoning" not in script.bodies[1]


async def test_list_of_parts_content_is_flattened_and_reasoning_parts_skipped() -> None:
    parts = [
        {"type": "thinking", "thinking": "ragionamento interno"},
        {"type": "text", "text": "Prima parte."},
        {"type": "text", "text": "Seconda parte."},
    ]
    text, _ = await _Script(_ok(parts)).analyst().analyze(prompt="ciao")
    assert text == "Prima parte.\nSeconda parte."


async def test_reasoning_fallback_when_content_is_empty(caplog: pytest.LogCaptureFixture) -> None:
    script = _Script(_ok(content="", reasoning="Il motore è sano."))
    with caplog.at_level(logging.WARNING, logger=ANALYST_LOGGER):
        text, _ = await script.analyst().analyze(prompt="ciao")
    assert text == "Il motore è sano."
    assert any("reasoning" in r.getMessage() for r in caplog.records)

    details = [{"type": "reasoning.text", "text": "Dettagli di ragionamento."}]
    text, _ = await _Script(_ok(content=None, reasoning_details=details)).analyst().analyze(prompt="ciao")
    assert text == "Dettagli di ragionamento."


async def test_http_502_is_retried_once_then_succeeds() -> None:
    script = _Script(httpx.Response(502, text="bad gateway"), _ok("Ok dopo retry."))
    text, _ = await script.analyst().analyze(prompt="ciao")
    assert text == "Ok dopo retry."
    assert len(script.bodies) == 2


async def test_http_502_twice_raises_and_logs_truncated_body(caplog: pytest.LogCaptureFixture) -> None:
    script = _Script(httpx.Response(502, text="X" * 2000))
    with caplog.at_level(logging.WARNING, logger=ANALYST_LOGGER):
        with pytest.raises(AIUpstreamError, match="502"):
            await script.analyst().analyze(prompt="ciao")
    assert len(script.bodies) == 2
    warnings = [r.getMessage() for r in caplog.records if "non-200" in r.getMessage()]
    assert len(warnings) == 2
    assert "status=502" in warnings[0]
    assert warnings[0].count("X") <= 500  # body truncated


async def test_http_429_is_retried_once_then_succeeds() -> None:
    script = _Script(httpx.Response(429, headers={"Retry-After": "0"}, text="slow down"), _ok("Ok."))
    text, _ = await script.analyst().analyze(prompt="ciao")
    assert text == "Ok."
    assert len(script.bodies) == 2


async def test_http_429_persistent_raises_after_single_retry() -> None:
    script = _Script(httpx.Response(429, text="slow down"))
    with pytest.raises(AIUpstreamError, match="429"):
        await script.analyst().analyze(prompt="ciao")
    assert len(script.bodies) == 2


async def test_timeout_is_retried_once() -> None:
    script = _Script(httpx.ReadTimeout("boom"), _ok("Dopo il timeout."))
    text, _ = await script.analyst().analyze(prompt="ciao")
    assert text == "Dopo il timeout."

    script = _Script(httpx.ReadTimeout("boom"))
    with pytest.raises(AIUpstreamError, match="rete"):
        await script.analyst().analyze(prompt="ciao")
    assert len(script.bodies) == 2


async def test_http_400_is_not_retried() -> None:
    script = _Script(httpx.Response(400, text="bad request"))
    with pytest.raises(AIUpstreamError, match="400"):
        await script.analyst().analyze(prompt="ciao")
    assert len(script.bodies) == 1


async def test_http_200_with_error_object_is_logged_and_raises(caplog: pytest.LogCaptureFixture) -> None:
    body = {"error": {"code": 400, "message": "provider rejected"}}
    script = _Script(httpx.Response(200, json=body))
    with caplog.at_level(logging.WARNING, logger=ANALYST_LOGGER):
        with pytest.raises(AIUpstreamError, match="choices"):
            await script.analyst().analyze(prompt="ciao")
    assert any("provider rejected" in r.getMessage() for r in caplog.records)


async def test_invalid_json_body_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    script = _Script(httpx.Response(200, content=b"<html>oops</html>"))
    with caplog.at_level(logging.WARNING, logger=ANALYST_LOGGER):
        with pytest.raises(AIUpstreamError):
            await script.analyst().analyze(prompt="ciao")
    assert any("invalid JSON body" in r.getMessage() for r in caplog.records)


async def test_analyze_strips_questions_from_answer() -> None:
    text, _ = await _Script(_ok("Il motore è sano. Vuoi sapere altro?\nCosa fare adesso: niente.")).analyst().analyze(
        prompt="ciao"
    )
    assert "?" not in text
    assert "Il motore è sano." in text and "Cosa fare adesso: niente." in text


def test_system_prompt_hard_rules_and_reference_values_kept() -> None:
    for needle in (
        "MAI fare domande",
        "italiano semplice",
        "espandi ogni sigla",
        "Non inventare mai valori",
        "Cosa fare adesso:",
        "85–95 °C",
        "13,8–14,4 V",
        "B1423",
    ):
        assert needle in YARIS_SYSTEM_PROMPT
    for needle in ("1750", "3000", "12,8–14,4 V", "JSON", "massimo 4"):
        assert needle in SESSION_REVIEW_SYSTEM_PROMPT


# ---------------------------------------------------------------------------
# helpers: JSON parsing / normalisation
# ---------------------------------------------------------------------------

GOOD_REVIEW: dict[str, Any] = {
    "health": {
        "headline": "Auto in buone condizioni",
        "status": "ok",
        "findings": [{"title": "Refrigerante", "detail": "Arriva a 90 °C.", "action": "Nessuna azione necessaria."}],
    },
    "coaching": {
        "headline": "Guida regolare",
        "score_comment": "Punteggio 82 su 100.",
        "points": [{"title": "Lugging", "detail": "3 episodi sotto 1750 giri."}],
    },
    "summary": "Auto sana, guida buona.",
}


def test_parse_json_object_handles_fences_and_prose() -> None:
    raw = json.dumps(GOOD_REVIEW)
    assert parse_json_object(raw) == GOOD_REVIEW
    assert parse_json_object(f"```json\n{raw}\n```") == GOOD_REVIEW
    assert parse_json_object(f"```\n{raw}\n```") == GOOD_REVIEW
    assert parse_json_object(f"Ecco il risultato:\n{raw}\nFine.") == GOOD_REVIEW
    for bad in ("", "niente json", "[1, 2]", "{rotto"):
        with pytest.raises(ValueError):
            parse_json_object(bad)


def test_normalize_session_review_caps_coerces_and_strips_questions() -> None:
    obj = {
        "health": {
            "headline": "Tutto bene. Vuoi un controllo?",
            "status": "BANANA",
            "findings": [{"title": f"t{i}", "detail": "d", "action": "a"} for i in range(7)] + ["junk"],
        },
        "coaching": {"headline": "h", "points": [{"title": f"p{i}", "detail": "d"} for i in range(9)]},
    }
    out = normalize_session_review(obj)
    assert out["health"]["status"] == "attention"
    assert len(out["health"]["findings"]) == 4
    assert len(out["coaching"]["points"]) == 4
    assert out["health"]["headline"] == "Tutto bene."
    assert out["coaching"]["score_comment"] == ""
    assert out["summary"]  # synthesised from headlines
    with pytest.raises(ValueError):
        normalize_session_review({"health": "x", "coaching": {}})
    with pytest.raises(ValueError):
        normalize_session_review({"health": {}, "coaching": {}})


def test_strip_questions_keeps_lines_made_only_of_questions() -> None:
    assert strip_questions("Nessuna domanda.") == "Nessuna domanda."
    assert strip_questions("Vuoi altro?") == "Vuoi altro."
    assert strip_questions("A. B? C.") == "A. C."


# ---------------------------------------------------------------------------
# OpenRouterAnalyst.review_session
# ---------------------------------------------------------------------------


async def test_review_session_sends_json_format_and_parses_fenced_json() -> None:
    script = _Script(_ok("```json\n" + json.dumps(GOOD_REVIEW) + "\n```"))
    review, model, prompt = await script.analyst().review_session(summary={"score": 82, "avg_ltft": 1.2})
    assert review["health"]["status"] == "ok"
    assert model == "anthropic/claude-haiku-5.5"
    assert script.bodies[0]["response_format"] == {"type": "json_object"}
    assert script.bodies[0]["messages"][0]["content"] == SESSION_REVIEW_SYSTEM_PROMPT
    assert '"score": 82' in prompt and '"score": 82' in script.bodies[0]["messages"][1]["content"]


async def test_review_session_retries_once_on_unparsable_output(caplog: pytest.LogCaptureFixture) -> None:
    script = _Script(_ok("Non è JSON, scusa."), _ok(json.dumps(GOOD_REVIEW)))
    with caplog.at_level(logging.WARNING, logger=ANALYST_LOGGER):
        review, _, _ = await script.analyst().review_session(summary={"score": 80})
    assert review["summary"] == "Auto sana, guida buona."
    assert len(script.bodies) == 2
    assert "JSON" in script.bodies[1]["messages"][-1]["content"]
    assert any("Non è JSON" in r.getMessage() for r in caplog.records)


async def test_review_session_fails_after_second_unparsable_output() -> None:
    script = _Script(_ok("niente json"))
    with pytest.raises(AIUpstreamError, match="JSON"):
        await script.analyst().review_session(summary={"score": 80})
    assert len(script.bodies) == 2


async def test_review_session_drops_response_format_when_provider_rejects_it() -> None:
    script = _Script(httpx.Response(400, text="response_format unsupported"), _ok(json.dumps(GOOD_REVIEW)))
    review, _, _ = await script.analyst().review_session(summary={"score": 80})
    assert review["coaching"]["headline"] == "Guida regolare"
    assert "response_format" in script.bodies[0]
    assert "response_format" not in script.bodies[1]


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------

KEY = {"X-API-Key": "test-key"}


def _app(db: Path, script: _Script | None = None, **kwargs: Any):
    script = script or _Script(_ok("Risposta."))
    return create_app(
        db_path=str(db),
        api_key="test-key",
        mock_mode=True,
        openrouter_api_key="or-key",
        openrouter_model="anthropic/claude-haiku-5.5",
        openrouter_transport=httpx.MockTransport(script),
        openrouter_retry_backoff=0,
        **kwargs,
    )


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


async def test_failed_analyze_attempt_is_persisted_with_status_error(tmp_path: Path) -> None:
    db = tmp_path / "f.db"
    app = _app(db, _Script(_ok(content="", finish_reason="stop")))
    async with app.router.lifespan_context(app):
        async with _client(app) as client:
            res = await client.post("/api/ai/analyze", json={"prompt": "Come sta?"}, headers=KEY)
            assert res.status_code == 502
    conn = sqlite3.connect(str(db))
    rows = conn.execute("SELECT status, error, response, kind, model FROM ai_analyses").fetchall()
    conn.close()
    assert len(rows) == 1
    status, error, response, kind, model = rows[0]
    assert status == "error" and "vuoto" in error and response == "" and kind == "analyze"
    assert model == "anthropic/claude-haiku-5.5"


async def test_successful_analyze_is_stored_with_status_ok(tmp_path: Path) -> None:
    db = tmp_path / "ok.db"
    app = _app(db)
    async with app.router.lifespan_context(app):
        async with _client(app) as client:
            assert (await client.post("/api/ai/analyze", json={"prompt": "Ciao"}, headers=KEY)).status_code == 200
    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT status, kind, error FROM ai_analyses").fetchall() == [("ok", "analyze", None)]
    conn.close()


def test_init_db_migrates_legacy_ai_analyses_table(tmp_path: Path) -> None:
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,
            odometer_km INTEGER, source TEXT NOT NULL, summary_json TEXT NOT NULL);
        CREATE TABLE ai_analyses (id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER REFERENCES sessions(id) ON DELETE SET NULL,
            timestamp TEXT NOT NULL, prompt TEXT NOT NULL, response TEXT NOT NULL, model TEXT NOT NULL);
        INSERT INTO ai_analyses (timestamp, prompt, response, model) VALUES ('2026-11-29T10:00:00+00:00','p','r','m');
        """
    )
    conn.commit()
    conn.close()

    storage = YarisStorage(db_path=db)
    storage.init_db()
    storage.init_db()  # idempotent
    saved = storage.save_ai_analysis_sync(
        prompt="p2", response="", model="m", kind="session_review", status="error", error="boom"
    )
    storage.close()

    conn = sqlite3.connect(str(db))
    session_cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
    assert "client_session_uuid" in session_cols
    cols = {r[1] for r in conn.execute("PRAGMA table_info(ai_analyses)")}
    assert {"kind", "status", "error", "client_session_uuid"} <= cols
    rows = conn.execute("SELECT id, kind, status, error FROM ai_analyses ORDER BY id").fetchall()
    conn.close()
    assert rows[0][1:] == ("analyze", "ok", None)  # legacy row keeps sensible defaults
    assert rows[1] == (saved.analysis_id, "session_review", "error", "boom")


async def test_session_review_endpoint_contract_and_storage(tmp_path: Path) -> None:
    db = tmp_path / "r.db"
    script = _Script(_ok(json.dumps(GOOD_REVIEW)))
    app = _app(db, script)
    summary = {
        "duration_min": 34,
        "distance_km": 21.4,
        "score": 82,
        "cold_stress_count": 1,
        "lugging_count": 3,
        "max_coolant_c": 91,
        "min_voltage_v": 13.1,
        "dtcs": ["B1423"],
        "highlights": ["3 episodi sotto 1750 giri"],
    }
    async with app.router.lifespan_context(app):
        async with _client(app) as client:
            sync = await client.post(
                "/api/sessions/sync", json={"source": "ble", "odometer_km": 130000}, headers=KEY
            )
            sid = sync.json()["id"]

            res = await client.post(
                "/api/ai/session-review",
                json={
                    "session_id": sid,
                    "client_session_uuid": "AAAA-1111",
                    "summary": summary,
                    "language": "it",
                },
                headers=KEY,
            )
            assert res.status_code == 200, res.text
            data = res.json()
            assert set(data) == {"health", "coaching", "summary", "model", "analysis_id"}
            assert data["health"]["status"] == "ok"
            assert data["health"]["findings"][0] == GOOD_REVIEW["health"]["findings"][0]
            assert set(data["coaching"]) == {"headline", "score_comment", "points"}
            assert data["model"] == "anthropic/claude-haiku-5.5"
            assert isinstance(data["analysis_id"], int)

            # minimal body: only summary is required
            ok = await client.post("/api/ai/session-review", json={"summary": {"score": 50}}, headers=KEY)
            assert ok.status_code == 200

    conn = sqlite3.connect(str(db))
    row = conn.execute(
        "SELECT kind, status, session_id, client_session_uuid, response FROM ai_analyses WHERE id = ?",
        (data["analysis_id"],),
    ).fetchone()
    conn.close()
    assert row[:4] == ("session_review", "ok", sid, "AAAA-1111")
    assert json.loads(row[4])["summary"] == "Auto sana, guida buona."


async def test_session_review_validation_auth_and_errors(tmp_path: Path) -> None:
    db = tmp_path / "v.db"
    script = _Script(_ok("niente json"))
    app = _app(db, script)
    async with app.router.lifespan_context(app):
        async with _client(app) as client:
            assert (await client.post("/api/ai/session-review", json={"summary": {"a": 1}})).status_code == 401
            assert (await client.post("/api/ai/session-review", json={}, headers=KEY)).status_code == 422
            assert (await client.post("/api/ai/session-review", json={"summary": {}}, headers=KEY)).status_code == 422
            big = {"x": "y" * 25_000}
            assert (await client.post("/api/ai/session-review", json={"summary": big}, headers=KEY)).status_code == 422
            missing = await client.post(
                "/api/ai/session-review", json={"session_id": 999, "summary": {"a": 1}}, headers=KEY
            )
            assert missing.status_code == 404

            before = len(script.bodies)
            bad = await client.post("/api/ai/session-review", json={"summary": {"a": 1}}, headers=KEY)
            assert bad.status_code == 502
            assert len(script.bodies) - before == 2  # one retry on unparsable JSON

    conn = sqlite3.connect(str(db))
    rows = conn.execute("SELECT kind, status, error, prompt FROM ai_analyses").fetchall()
    conn.close()
    assert len(rows) == 1 and rows[0][:2] == ("session_review", "error") and "JSON" in rows[0][2]


# ---------------------------------------------------------------------------
# Rate limit / daily cap
# ---------------------------------------------------------------------------


def test_limiter_sliding_window_and_daily_cap_with_fake_clock() -> None:
    now = [1_000_000.0]  # 1970-01-12
    limiter = AIRateLimiter(per_hour=2, daily_cap=3, clock=lambda: now[0])
    assert limiter.check("a").allowed and limiter.check("a").allowed
    blocked = limiter.check("a")
    assert not blocked.allowed and 1 <= blocked.retry_after <= 3600
    assert limiter.check("b").allowed  # other IP unaffected, but this is the 3rd call of the day
    daily = limiter.check("c")
    assert not daily.allowed and "giornaliero" in daily.reason and daily.retry_after >= 1

    now[0] += 3600  # window slides, but still the same UTC day -> cap still applies
    assert not limiter.check("a").allowed
    now[0] += 86_400  # next UTC day
    assert limiter.check("a").allowed


def test_limiter_reads_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("YARIS_AI_RATE_PER_HOUR", "7")
    monkeypatch.setenv("YARIS_AI_DAILY_CAP", "11")
    limiter = AIRateLimiter()
    assert (limiter.per_hour, limiter.daily_cap) == (7, 11)
    monkeypatch.setenv("YARIS_AI_RATE_PER_HOUR", "abc")
    monkeypatch.delenv("YARIS_AI_DAILY_CAP")
    limiter = AIRateLimiter()
    assert (limiter.per_hour, limiter.daily_cap) == (20, 300)


async def test_ai_endpoints_return_429_with_retry_after_per_ip(tmp_path: Path) -> None:
    app = _app(tmp_path / "rl.db", _Script(_ok(json.dumps(GOOD_REVIEW))), ai_rate_per_hour=2, ai_daily_cap=100)
    async with app.router.lifespan_context(app):
        async with _client(app) as client:
            # unauthenticated calls never consume quota
            for _ in range(5):
                assert (await client.post("/api/ai/analyze", json={"prompt": "x"})).status_code == 401
            assert (await client.post("/api/ai/analyze", json={"prompt": "uno"}, headers=KEY)).status_code == 200
            # the limit is shared across /api/ai/* endpoints
            assert (
                await client.post("/api/ai/session-review", json={"summary": {"a": 1}}, headers=KEY)
            ).status_code == 200
            limited = await client.post("/api/ai/analyze", json={"prompt": "tre"}, headers=KEY)
            assert limited.status_code == 429
            assert int(limited.headers["Retry-After"]) >= 1
            assert "ora" in limited.json()["detail"]
            # a different client (behind the loopback reverse proxy) has its own bucket
            other = await client.post(
                "/api/ai/analyze",
                json={"prompt": "altro"},
                headers={**KEY, "X-Forwarded-For": "203.0.113.9"},
            )
            assert other.status_code == 200
            # non-AI routes are never limited
            assert (await client.get("/api/sessions", headers=KEY)).status_code == 200


async def test_ai_daily_cap_returns_429_until_utc_midnight(tmp_path: Path) -> None:
    app = _app(tmp_path / "cap.db", ai_rate_per_hour=100, ai_daily_cap=2)
    async with app.router.lifespan_context(app):
        async with _client(app) as client:
            for ip in ("198.51.100.1", "198.51.100.2"):
                res = await client.post(
                    "/api/ai/analyze", json={"prompt": "x"}, headers={**KEY, "X-Forwarded-For": ip}
                )
                assert res.status_code == 200
            capped = await client.post(
                "/api/ai/analyze", json={"prompt": "x"}, headers={**KEY, "X-Forwarded-For": "198.51.100.3"}
            )
            assert capped.status_code == 429
            assert "giornaliero" in capped.json()["detail"]
            assert 1 <= int(capped.headers["Retry-After"]) <= 86_400


# ---------------------------------------------------------------------------
# Trends and DTC history
# ---------------------------------------------------------------------------


async def _seed(client: httpx.AsyncClient) -> None:
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)

    def ts(days_ago: float) -> str:
        return (now - timedelta(days=days_ago)).isoformat(timespec="seconds")

    def dtc(code: str, ecu: str = "ECM") -> dict[str, Any]:
        return {
            "total_dtcs": 1,
            "ecu_results": [
                {
                    "ecu_key": "x",
                    "ecu_name": ecu,
                    "tx_header": "7E0",
                    "rx_header": "7E8",
                    "dtcs": [
                        {
                            "code": code,
                            "raw_bytes": "00",
                            "category": "Powertrain",
                            "state": "confirmed",
                            "description": f"desc {code}",
                        }
                    ],
                }
            ],
        }

    def sample(t: str, ltft: float, stft: float, v: float, c: float) -> dict[str, Any]:
        return {"timestamp": t, "ltft": ltft, "stft": stft, "voltage_v": v, "coolant_temp_c": c}

    payloads = [
        # oldest, outside the default 30 day window
        {"source": "ble", "timestamp": ts(60), "samples": [sample(ts(60), 9.0, 9.0, 12.0, 50.0)], "dtcs": dtc("P0171")},
        {
            "source": "ble",
            "timestamp": ts(20),
            "samples": [sample(ts(20), 2.0, 1.0, 14.0, 80.0), sample(ts(20), 4.0, 3.0, 14.2, 90.0)],
            "dtcs": dtc("P0171"),
        },
        {"source": "ble", "timestamp": ts(5), "samples": [sample(ts(5), -1.0, 0.0, 13.8, 88.0)], "dtcs": dtc("P0171")},
        {"source": "mock", "timestamp": ts(1), "samples": [sample(ts(1), 7.0, 7.0, 12.9, 70.0)]},
        # no samples at all -> falls back to the value stored in summary_json
        {
            "source": "ble",
            "timestamp": ts(0.5),
            "telemetry": {
                "ecu_header": "7E8",
                "readings": [
                    {"pid": "0107", "name": "LTFT", "value": 0.5, "unit": "%"},
                    {"pid": "0105", "name": "Coolant", "value": 92, "unit": "°C"},
                ],
            },
            "dtcs": dtc("B1423", "HVAC"),
        },
    ]
    for p in payloads:
        res = await client.post("/api/sessions/sync", json=p, headers=KEY)
        assert res.status_code == 201, res.text


async def test_trends_endpoint(tmp_path: Path) -> None:
    app = _app(tmp_path / "t.db")
    async with app.router.lifespan_context(app):
        async with _client(app) as client:
            await _seed(client)

            res = await client.get("/api/trends", params={"metric": "ltft", "days": 30}, headers=KEY)
            assert res.status_code == 200
            data = res.json()
            assert (data["metric"], data["unit"], data["days"]) == ("ltft", "%", 30)
            # 60 day-old session excluded; per-session AVG of samples; oldest first
            assert [p["value"] for p in data["points"]] == [3.0, -1.0, 7.0, 0.5]
            assert [p["sample_count"] for p in data["points"]] == [2, 1, 1, 1]
            assert data["count"] == 4 and data["min"] == -1.0 and data["max"] == 7.0
            assert data["avg"] == pytest.approx(2.375)
            assert data["points"][0]["timestamp"] < data["points"][1]["timestamp"]

            wide = await client.get("/api/trends", params={"metric": "ltft", "days": 90}, headers=KEY)
            assert wide.json()["points"][0]["value"] == 9.0

            ble_only = await client.get(
                "/api/trends", params={"metric": "voltage", "source": "ble"}, headers=KEY
            )
            assert [p["value"] for p in ble_only.json()["points"]] == [14.1, 13.8]  # last session: no voltage

            coolant = await client.get("/api/trends", params={"metric": "coolant"}, headers=KEY)
            assert [p["value"] for p in coolant.json()["points"]] == [85.0, 88.0, 70.0, 92.0]

            stft = await client.get("/api/trends", params={"metric": "stft"}, headers=KEY)
            assert [p["value"] for p in stft.json()["points"]] == [2.0, 0.0, 7.0]

            assert (await client.get("/api/trends", params={"metric": "rpm"}, headers=KEY)).status_code == 422
            assert (await client.get("/api/trends", headers=KEY)).status_code == 422
            assert (
                await client.get("/api/trends", params={"metric": "ltft", "days": 0}, headers=KEY)
            ).status_code == 422
            assert (await client.get("/api/trends", params={"metric": "ltft"})).status_code == 401

            empty = await client.get(
                "/api/trends", params={"metric": "ltft", "days": 1, "source": "nope"}, headers=KEY
            )
            assert empty.json()["points"] == [] and empty.json()["avg"] is None


async def test_dtc_history_endpoint(tmp_path: Path) -> None:
    app = _app(tmp_path / "d.db")
    async with app.router.lifespan_context(app):
        async with _client(app) as client:
            assert (await client.get("/api/dtc-history")).status_code == 401
            assert (await client.get("/api/dtc-history", headers=KEY)).json() == []

            await _seed(client)
            res = await client.get("/api/dtc-history", headers=KEY)
            assert res.status_code == 200
            items = {i["code"]: i for i in res.json()}
            assert set(items) == {"P0171", "B1423"}
            p0171 = items["P0171"]
            assert p0171["sessions_count"] == 3
            assert p0171["first_seen"] < p0171["last_seen"]
            assert p0171["ecus"] == ["ECM"] and p0171["description"] == "desc P0171"
            assert items["B1423"]["sessions_count"] == 1
            assert items["B1423"]["ecus"] == ["HVAC"]
            # newest last_seen first
            assert [i["code"] for i in res.json()] == ["B1423", "P0171"]
            assert (await client.get("/api/dtc-history", params={"limit": 1}, headers=KEY)).json()[0][
                "code"
            ] == "B1423"


async def test_session_sync_idempotent_with_client_session_uuid(tmp_path: Path) -> None:
    db = tmp_path / "dedup.db"
    app = _app(db)
    async with app.router.lifespan_context(app):
        async with _client(app) as client:
            payload = {
                "client_session_uuid": "11111111-2222-3333-4444-555555555555",
                "source": "ble",
                "odometer_km": 129900,
                "notes": "Primo invio",
            }
            first = await client.post("/api/sessions/sync", json=payload, headers=KEY)
            assert first.status_code == 201
            second = await client.post("/api/sessions/sync", json=payload, headers=KEY)
            assert second.status_code == 201
            assert second.json()["id"] == first.json()["id"]
            assert second.json()["client_session_uuid"] == payload["client_session_uuid"]
            sessions = (await client.get("/api/sessions", headers=KEY)).json()
            assert len(sessions) == 1


async def test_production_mode_rejects_mock_query(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("YARIS_OBD_MOCK", raising=False)
    app = create_app(db_path=str(tmp_path / "prod.db"), api_key="test-key")
    async with app.router.lifespan_context(app):
        async with _client(app) as client:
            assert (await client.get("/health")).json()["mode"] == "ble"
            res = await client.get("/api/obd/telemetry?source=mock", headers=KEY)
            assert res.status_code == 403


async def test_analyze_structured_context_and_explain_term(tmp_path: Path) -> None:
    script = _Script(_ok("Spiegazione chiara.\nCosa fare adesso: nessuna azione necessaria."))
    app = _app(tmp_path / "ctx.db", script)
    async with app.router.lifespan_context(app):
        async with _client(app) as client:
            res = await client.post(
                "/api/ai/analyze",
                json={
                    "prompt": "Spiega questi monitoraggi",
                    "include_latest_snapshot": False,
                    "readiness": {
                        "mil_on": False,
                        "emissions_dtc_count": 0,
                        "monitors": [{"name": "Catalyst", "supported": True, "ready": False}],
                    },
                    "hvac": {
                        "dtcs": [
                            {
                                "code": "B1423",
                                "raw_bytes": "94 23",
                                "category": "Body",
                                "state": "confirmed",
                                "description": "Pressione A/C anomala",
                            }
                        ],
                        "troubleshooting_notes": ["Verifica pressione R134a"],
                    },
                    "freeze_frame": {
                        "dtc_code": "P0171",
                        "readings": [{"pid": "0205", "name": "Coolant", "value": 88, "unit": "°C"}],
                    },
                },
                headers=KEY,
            )
            assert res.status_code == 200
            sent = script.bodies[0]["messages"][1]["content"]
            assert "Catalyst" in sent
            assert "B1423" in sent
            assert "P0171" in sent

            term_res = await client.post(
                "/api/ai/explain-term",
                json={
                    "term": "LTFT",
                    "context": "Schermata Diagnosi",
                    "readiness": {"mil_on": False, "emissions_dtc_count": 0, "monitors": []},
                },
                headers=KEY,
            )
            assert term_res.status_code == 200
            assert "LTFT" in script.bodies[1]["messages"][1]["content"]
