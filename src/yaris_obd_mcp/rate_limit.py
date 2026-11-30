"""In-memory guard rails for the paid /api/ai/* endpoints.

Two independent limits, both process-local (they reset on restart, which is
acceptable for a single-instance personal gateway):

* per client IP, sliding window of one hour (default 20 calls)
* global per UTC day (default 300 calls)

Only calls that pass both checks are counted.
"""

from __future__ import annotations

import math
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

DEFAULT_RATE_PER_HOUR = 20
DEFAULT_DAILY_CAP = 300
WINDOW_SECONDS = 3600
_MAX_TRACKED_IPS = 5000


def _env_positive_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


@dataclass(frozen=True)
class RateDecision:
    allowed: bool
    retry_after: int = 0
    reason: str = ""


class AIRateLimiter:
    """Thread-safe per-IP hourly limiter plus a global daily cap."""

    def __init__(
        self,
        *,
        per_hour: int | None = None,
        daily_cap: int | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.per_hour = per_hour if per_hour is not None else _env_positive_int(
            "YARIS_AI_RATE_PER_HOUR", DEFAULT_RATE_PER_HOUR
        )
        self.daily_cap = daily_cap if daily_cap is not None else _env_positive_int(
            "YARIS_AI_DAILY_CAP", DEFAULT_DAILY_CAP
        )
        self._clock = clock
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}
        self._day: str = ""
        self._day_count = 0

    def _seconds_to_utc_midnight(self, now: float) -> int:
        dt = datetime.fromtimestamp(now, tz=timezone.utc)
        midnight = (dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return max(1, math.ceil((midnight - dt).total_seconds()))

    def check(self, client_ip: str) -> RateDecision:
        """Register one call for `client_ip` if allowed, otherwise explain when to retry."""
        now = self._clock()
        today = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d")
        with self._lock:
            if today != self._day:
                self._day, self._day_count = today, 0

            if self._day_count >= self.daily_cap:
                return RateDecision(
                    False,
                    self._seconds_to_utc_midnight(now),
                    f"Limite giornaliero di {self.daily_cap} chiamate AI raggiunto.",
                )

            hits = self._hits.setdefault(client_ip, deque())
            while hits and now - hits[0] >= WINDOW_SECONDS:
                hits.popleft()
            if len(hits) >= self.per_hour:
                retry = max(1, math.ceil(WINDOW_SECONDS - (now - hits[0])))
                return RateDecision(
                    False,
                    retry,
                    f"Limite di {self.per_hour} chiamate AI all'ora raggiunto.",
                )

            hits.append(now)
            self._day_count += 1
            if len(self._hits) > _MAX_TRACKED_IPS:
                self._prune(now)
            return RateDecision(True)

    def _prune(self, now: float) -> None:
        for ip in [k for k, q in self._hits.items() if not q or now - q[-1] >= WINDOW_SECONDS]:
            del self._hits[ip]
