"""Configured streams and the scan batches they produce."""

from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

from .models import ClockSource, DeviceInfo, InputMode, SamplingKind, VoltageRange


@dataclass(frozen=True, slots=True, kw_only=True)
class ChannelInfo:
    column: int
    id: str
    name: str
    unit: str
    range: VoltageRange
    input_mode: InputMode


@dataclass(frozen=True, slots=True, kw_only=True)
class StreamInfo:
    device: DeviceInfo
    channels: tuple[ChannelInfo, ...]
    requested_scan_rate_hz: float
    scan_rate_hz: float
    sampling: SamplingKind
    channel_skew_s: tuple[float, ...] | None
    clock: ClockSource
    max_read_scans: int
    dtype: str = "float64"
    # Minimum read timeout for adapters that deliver scans in packets.
    min_latency_s: float = 0.0


@dataclass(frozen=True, slots=True, kw_only=True, eq=False)
class SampleBatch:
    """A block of scans in channel order.

    Pass a dedicated array. Construction marks it read-only in place.
    """

    stream: StreamInfo
    data: NDArray[np.float64]
    first_index: int
    host_received_ns: int

    def __post_init__(self) -> None:
        if self.data.ndim != 2 or self.data.shape[1] != len(self.stream.channels):
            raise ValueError("Batch data needs one column per stream channel.")
        if self.data.dtype != np.float64 or not self.data.flags.c_contiguous:
            raise ValueError("Batch data must be a C-contiguous float64 array.")
        self.data.setflags(write=False)

    @property
    def n_scans(self) -> int:
        return int(self.data.shape[0])

    @property
    def next_index(self) -> int:
        return self.first_index + self.n_scans
