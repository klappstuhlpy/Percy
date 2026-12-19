from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

__all__ = ("QueryTracker", "SlowQuery")

log = logging.getLogger(__name__)

#: How often the event loop is sampled, and the lateness worth a warning of its own.
STALL_TICK_SECONDS = 0.1
STALL_WARNING_MS = 500.0


@dataclass(slots=True)
class SlowQuery:
    """A single slow query record."""
    query: str
    duration_ms: float
    pool_wait_ms: float = 0.0
    loop_stall_ms: float = 0.0
    timestamp: float = field(default_factory=time.time)

    @property
    def query_preview(self) -> str:
        """First 120 chars of the query for display."""
        return self.query[:120] + ("..." if len(self.query) > 120 else "")


class QueryTracker:
    """Tracks database query execution times and logs slow queries.

    A timed query includes waiting for a pool connection and any time the event loop was too busy to
    read the result. Time lost to a stalled loop says nothing about the query, so it does not count
    towards the threshold; the stall gets its own warning instead.

    Usage::

        tracker = QueryTracker(threshold_ms=100)
        tracker.record("SELECT ...", duration_ms=150.3)
        # -> logs a warning and stores it in the slow queries buffer
    """

    def __init__(self, *, threshold_ms: float = 100.0, buffer_size: int = 50) -> None:
        self._threshold_ms = threshold_ms
        self._slow_queries: deque[SlowQuery] = deque(maxlen=buffer_size)
        self._total_queries: int = 0
        self._total_time_ms: float = 0.0
        self._loop_stall_ms: float = 0.0
        self._stall_timer: asyncio.TimerHandle | None = None

    def start_stall_watch(self, loop: asyncio.AbstractEventLoop) -> None:
        """Samples the loop by how late a repeating timer fires. A blocking call or a busy thread makes it late."""
        due = time.perf_counter() + STALL_TICK_SECONDS

        def tick() -> None:
            nonlocal due
            now = time.perf_counter()
            late_ms = max(0.0, (now - due) * 1000.0)
            self._loop_stall_ms += late_ms
            if late_ms >= STALL_WARNING_MS:
                log.warning("Event loop stalled for %.0fms.", late_ms)
            due = now + STALL_TICK_SECONDS
            self._stall_timer = loop.call_later(STALL_TICK_SECONDS, tick)

        self._stall_timer = loop.call_later(STALL_TICK_SECONDS, tick)

    def stop_stall_watch(self) -> None:
        if self._stall_timer is not None:
            self._stall_timer.cancel()
            self._stall_timer = None

    @property
    def loop_stall_ms(self) -> float:
        """Total event loop lateness so far; the difference across a query is what it lost to stalls."""
        return self._loop_stall_ms

    def record(self, query: str, duration_ms: float, *, pool_wait_ms: float = 0.0, loop_stall_ms: float = 0.0) -> None:
        """Record a query execution. Logs if it exceeds the threshold."""
        self._total_queries += 1
        self._total_time_ms += duration_ms

        if duration_ms - loop_stall_ms >= self._threshold_ms:
            slow = SlowQuery(query=query, duration_ms=duration_ms, pool_wait_ms=pool_wait_ms, loop_stall_ms=loop_stall_ms)
            self._slow_queries.append(slow)
            log.warning(
                "Slow query (%.1fms, of which pool wait %.1fms, event loop stall %.1fms): %.120s",
                duration_ms,
                pool_wait_ms,
                loop_stall_ms,
                query.replace("\n", " "),
            )

    @property
    def total_queries(self) -> int:
        return self._total_queries

    @property
    def avg_duration_ms(self) -> float:
        if self._total_queries == 0:
            return 0.0
        return self._total_time_ms / self._total_queries

    def slow_queries(self, limit: int = 10) -> list[dict[str, Any]]:
        """Return the most recent slow queries for inspection."""
        sorted_q = sorted(self._slow_queries, key=lambda q: q.duration_ms, reverse=True)
        return [
            {
                "query": q.query_preview,
                "duration_ms": round(q.duration_ms, 2),
                "pool_wait_ms": round(q.pool_wait_ms, 2),
                "loop_stall_ms": round(q.loop_stall_ms, 2),
            }
            for q in sorted_q[:limit]
        ]

    def summary(self) -> dict[str, Any]:
        """Full metrics summary."""
        return {
            "total_queries": self._total_queries,
            "avg_duration_ms": round(self.avg_duration_ms, 2),
            "slow_query_count": len(self._slow_queries),
            "threshold_ms": self._threshold_ms,
            "slowest_queries": self.slow_queries(5),
        }
