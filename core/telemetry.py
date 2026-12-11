"""运行期指标：记录最近的搜索、解析、发送与登录请求。

只保存在内存里，随插件重启清空；需要长期数据时以数据库中的播放历史为准。
"""

from __future__ import annotations

import time
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any

EVENT_LIMIT = 400


@dataclass(slots=True)
class Event:
    """One music request observed by the plugin."""

    ts: float
    kind: str
    ok: bool
    platform: str = ""
    query: str = ""
    detail: str = ""
    ms: int = 0

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-ready copy with rounded timing."""
        return {
            "ts": round(self.ts, 3),
            "kind": self.kind,
            "ok": self.ok,
            "platform": self.platform,
            "query": self.query,
            "detail": self.detail,
            "ms": self.ms,
        }


class Telemetry:
    """Keep a bounded ring of recent events plus derived counters."""

    def __init__(self, limit: int = EVENT_LIMIT):
        self._events: deque[Event] = deque(maxlen=limit)
        self._limit = limit
        self.started_at = time.time()

    def record(
        self,
        kind: str,
        *,
        ok: bool = True,
        platform: str = "",
        query: str = "",
        detail: str = "",
        ms: float | int = 0,
    ) -> None:
        """Append one event, truncated so the console payload stays small."""
        self._events.append(
            Event(
                ts=time.time(),
                kind=kind,
                ok=bool(ok),
                platform=(platform or "").strip()[:24],
                query=(query or "").strip()[:80],
                detail=str(detail or "").strip()[:120],
                ms=max(0, int(ms)),
            )
        )

    def clear(self) -> None:
        """Drop every recorded event; counters restart from empty."""
        self._events.clear()
        self.started_at = time.time()

    def events(
        self, *, limit: int = 80, kind: str = "", ok: bool | None = None
    ) -> list[dict[str, Any]]:
        """Return newest-first events filtered by kind and outcome."""
        items = [
            event.snapshot()
            for event in reversed(self._events)
            if (not kind or event.kind == kind) and (ok is None or event.ok is ok)
        ]
        return items[: max(1, min(limit, self._limit))]

    @staticmethod
    def _percentile(values: list[int], ratio: float) -> int:
        """Return a nearest-rank percentile for a nonempty list."""
        if not values:
            return 0
        ordered = sorted(values)
        return ordered[min(len(ordered) - 1, int(len(ordered) * ratio))]

    def summary(self) -> dict[str, Any]:
        """Aggregate counters, latency and per-source traffic for the console."""
        events = list(self._events)
        day_start = (
            datetime.now()
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
        kinds: list[dict[str, Any]] = []
        for kind in sorted({event.kind for event in events}):
            group = [event for event in events if event.kind == kind]
            timings = [event.ms for event in group if event.ms]
            kinds.append(
                {
                    "kind": kind,
                    "total": len(group),
                    "ok": sum(event.ok for event in group),
                    "failed": sum(not event.ok for event in group),
                    "avg_ms": round(sum(timings) / len(timings)) if timings else 0,
                    "p95_ms": self._percentile(timings, 0.95),
                }
            )
        platforms = Counter(
            event.platform for event in events if event.ok and event.platform
        )
        timings = [event.ms for event in events if event.ms]
        return {
            "total": len(events),
            "failed": sum(not event.ok for event in events),
            "today": sum(event.ts >= day_start for event in events),
            "avg_ms": round(sum(timings) / len(timings)) if timings else 0,
            "kinds": kinds,
            "platforms": [
                {"platform": name, "requests": count}
                for name, count in platforms.most_common(8)
            ],
            "recent": self.events(limit=12),
        }
