"""Acquisition and recording events shared with sinks."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType

__all__ = ["EventKind", "IntegrityEvent"]


class EventKind(StrEnum):
    STARTED = "started"
    STOPPED = "stopped"
    STOP_REQUESTED = "stop_requested"
    OVERRUN = "overrun"
    DISCONTINUITY = "discontinuity"
    TIMEOUT = "timeout"
    DISCONNECTED = "disconnected"
    DEVICE_ERROR = "device_error"
    SINK_ERROR = "sink_error"
    BACKPRESSURE = "backpressure"
    CLOCK_ANCHOR = "clock_anchor"
    TAP_DROPS = "tap_drops"
    COMMIT = "commit"


@dataclass(frozen=True, slots=True, kw_only=True)
class IntegrityEvent:
    kind: EventKind
    scan_index: int | None
    host_perf_ns: int
    message: str
    details: Mapping[str, str | int | float] = field(default_factory=dict, hash=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "details", MappingProxyType(dict(self.details)))
