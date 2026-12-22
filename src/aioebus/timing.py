"""How long our own telegram bytes take: from writing a SEND to the adapter until
its echo comes back.

Byte by byte, the adapter puts the next byte of our telegram on the bus only
once our SEND for it arrives; until then the bus is idle in the middle of our
telegram. One byte lasts about 4.2 ms at 2400 baud; the rest of the time from
SEND to echo is the network both ways and the host (the event loop waking up),
which is about the gap that precedes the byte on the bus. Long gaps can make
other devices take our telegram as broken.

Measurement only: nothing here changes how we send.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Final

SLOW_ECHO: Final = 0.020  # s from SEND to echo counted as slow (gap of ~16 ms)
SLOW_KEPT: Final = 50  # the latest slow echoes kept for a diagnostic dump


@dataclass
class EchoTiming:
    """Running figures over every own byte sent on its own since the start."""

    count: int = 0
    total: float = 0.0  # s, summed
    longest: float = 0.0  # s
    slow: int = 0  # echoes slower than SLOW_ECHO
    # the latest slow ones: wall clock (time.time()), seconds, destination
    recent_slow: deque[tuple[float, float, int]] = field(
        default_factory=lambda: deque(maxlen=SLOW_KEPT))

    def add(self, seconds: float, zz: int, at: float) -> None:
        """One echo came back ``seconds`` after its SEND (a telegram to ``zz``)."""
        self.count += 1
        self.total += seconds
        self.longest = max(self.longest, seconds)
        if seconds > SLOW_ECHO:
            self.slow += 1
            self.recent_slow.append((at, seconds, zz))

    @property
    def mean(self) -> float | None:
        return self.total / self.count if self.count else None

    def as_dict(self) -> dict[str, object]:
        mean = self.mean
        return {
            "count": self.count,
            "mean_ms": round(mean * 1000, 2) if mean is not None else None,
            "max_ms": round(self.longest * 1000, 2),
            "slow": self.slow,
            "slow_ms": round(SLOW_ECHO * 1000, 2),
            "recent_slow": [{"at": at, "ms": round(s * 1000, 2), "zz": f"{zz:02x}"}
                            for at, s, zz in self.recent_slow],
        }
