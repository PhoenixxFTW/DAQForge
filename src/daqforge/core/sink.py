"""The recording boundary used by acquisition sessions and sinks."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Protocol

from .events import IntegrityEvent
from .stream import SampleBatch, StreamInfo

__all__ = ["RunInfo", "RunOutcome", "RunStatus", "Sink", "StopReason"]


@dataclass(frozen=True, slots=True, kw_only=True)
class RunInfo:
    run_id: str
    stream: StreamInfo
    anchor_wall_ns: int
    anchor_perf_ns: int
    start_perf_ns: tuple[int, int]
    clock_resolution_s: tuple[tuple[str, float], ...]
    metadata: Mapping[str, str] = field(default_factory=dict, hash=False)

    def __post_init__(self) -> None:
        # Make the run metadata an independent, read-only snapshot.
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))


class RunStatus(StrEnum):
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"


class StopReason(StrEnum):
    SCAN_COUNT = "scan_count"
    REQUESTED = "requested"
    ERROR = "error"


@dataclass(frozen=True, slots=True, kw_only=True)
class RunOutcome:
    status: RunStatus
    stop_reason: StopReason
    scans: int
    error: str | None = None


class Sink(Protocol):
    """All calls for one run are made serially on the writer thread.

    An open() that raises is responsible for releasing its partial resources.
    """

    def open(self, run: RunInfo) -> None:
        """Start a run and get the recording destination ready for data."""

    def write(self, batch: SampleBatch) -> None:
        """Record the next batch of samples from the run."""

    def write_event(self, event: IntegrityEvent) -> None:
        """Record an integrity event for this run."""

    def close(self, outcome: RunOutcome) -> None:
        """Finish the run and report whether it completed or failed."""
